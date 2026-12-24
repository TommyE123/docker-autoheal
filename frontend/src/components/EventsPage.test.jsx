import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { screen, waitFor, act, fireEvent } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderWithQueryClient } from "../test/renderWithQueryClient";

vi.mock("../services/api", () => ({
  getEvents: vi.fn(),
  clearEvents: vi.fn(),
  getContainers: vi.fn(),
}));

import { getEvents, clearEvents, getContainers } from "../services/api";
import EventsPage from "./EventsPage";

const sampleEvents = [
  {
    container_id: "abc123",
    container_name: "web-app",
    event_type: "restart",
    status: "success",
    message: "Container restarted",
    restart_count: 1,
    timestamp: "2024-01-01T00:00:00Z",
  },
];

const multipleEvents = [
  {
    container_id: "abc123",
    container_name: "web-app",
    event_type: "restart",
    status: "success",
    message: "Container restarted",
    restart_count: 1,
    timestamp: "2024-01-01T00:00:00Z",
  },
  {
    container_id: "def456",
    container_name: "db",
    event_type: "quarantine",
    status: "quarantined",
    message: "Container quarantined after repeated failures",
    restart_count: 3,
    timestamp: "2024-01-02T12:30:00Z",
  },
  {
    container_id: "ghi789",
    container_name: "cache",
    event_type: "health_check_failed",
    status: "failure",
    message: "Health check failed",
    restart_count: 0,
    timestamp: "2024-01-03T08:15:00Z",
  },
];

beforeEach(() => {
  vi.clearAllMocks();
  getContainers.mockResolvedValue({ data: [] });
});

afterEach(() => {
  vi.restoreAllMocks();
});

// TanStack Query reads document.visibilityState and listens for
// visibilitychange bubbling up to window.
const setTabVisibility = (state) => {
  vi.spyOn(document, "visibilityState", "get").mockReturnValue(state);
  document.dispatchEvent(new Event("visibilitychange", { bubbles: true }));
};
const showTab = () => act(() => setTabVisibility("visible"));
const hideTab = () => act(() => setTabVisibility("hidden"));

describe("EventsPage", () => {
  it('shows a "no events" message when there are none', async () => {
    getEvents.mockResolvedValue({ data: [] });

    renderWithQueryClient(<EventsPage />);

    expect(
      await screen.findByText(/no events recorded yet/i),
    ).toBeInTheDocument();
  });

  it("renders fetched events with their container name and status", async () => {
    getEvents.mockResolvedValue({ data: sampleEvents });

    renderWithQueryClient(<EventsPage />);

    expect(await screen.findByText("web-app")).toBeInTheDocument();
    expect(screen.getByText("success")).toBeInTheDocument();
  });

  it("logs an error and stops loading when fetching events fails", async () => {
    const consoleErrorSpy = vi
      .spyOn(console, "error")
      .mockImplementation(() => {});
    getEvents.mockRejectedValue(new Error("network error"));

    renderWithQueryClient(<EventsPage />);

    expect(await screen.findByRole("alert")).toHaveTextContent(
      /failed to load events/i,
    );

    expect(
      screen.queryByText(/no events recorded yet/i),
    ).not.toBeInTheDocument();

    expect(consoleErrorSpy).toHaveBeenCalledWith(
      "Failed to load events:",
      expect.any(Error),
    );

    consoleErrorSpy.mockRestore();
  });

  it("clears the fetch error after a successful retry", async () => {
    const user = userEvent.setup();
    const consoleErrorSpy = vi
      .spyOn(console, "error")
      .mockImplementation(() => {});

    getEvents
      .mockRejectedValueOnce(new Error("network error"))
      .mockResolvedValueOnce({ data: sampleEvents });

    renderWithQueryClient(<EventsPage />);

    expect(await screen.findByRole("alert")).toHaveTextContent(
      /failed to load events/i,
    );

    await user.click(screen.getByRole("button", { name: /refresh/i }));

    expect(
      await screen.findByRole("heading", { name: "web-app" }),
    ).toBeInTheDocument();

    expect(screen.queryByRole("alert")).not.toBeInTheDocument();

    consoleErrorSpy.mockRestore();
  });

  it("renders multiple events of different types with their fields and timestamps", async () => {
    getEvents.mockResolvedValue({ data: multipleEvents });

    renderWithQueryClient(<EventsPage />);

    await screen.findByText("web-app");
    expect(screen.getByText("db")).toBeInTheDocument();
    expect(screen.getByText("cache")).toBeInTheDocument();

    expect(screen.getByText("restart")).toBeInTheDocument();
    expect(screen.getByText("quarantine")).toBeInTheDocument();
    expect(screen.getByText("health_check_failed")).toBeInTheDocument();

    expect(screen.getByText("quarantined")).toBeInTheDocument();
    expect(screen.getByText("failure")).toBeInTheDocument();

    expect(screen.getByText("Health check failed")).toBeInTheDocument();
    expect(screen.getByText("abc123")).toBeInTheDocument();
    expect(screen.getByText("Restarts: 3")).toBeInTheDocument();

    expect(screen.getByText("Jan 3, 2024, 8:15:00 AM")).toBeInTheDocument();
  });

  it("lists the newest event first with a colour for its outcome", async () => {
    getEvents.mockResolvedValue({ data: multipleEvents });

    renderWithQueryClient(<EventsPage />);

    await screen.findByText("web-app");
    expect(
      screen
        .getAllByRole("heading", { level: 6 })
        .map((heading) => heading.textContent),
    ).toEqual(["cache", "db", "web-app"]);
    for (const [status, variant] of [
      ["success", "success"],
      ["failure", "danger"],
      ["quarantined", "warning"],
    ]) {
      const badge = screen.getByText(status);
      expect(badge).toHaveClass(`bg-${variant}`);
      expect(badge.closest(".event-item")).toHaveClass(`border-${variant}`);
    }
  });

  it.each([
    [sampleEvents, "1 event will be permanently deleted"],
    [multipleEvents, "3 events will be permanently deleted"],
  ])("says how many events Clear All deletes", async (events, text) => {
    const user = userEvent.setup();
    getEvents.mockResolvedValue({ data: events });

    renderWithQueryClient(<EventsPage />);
    await screen.findByText("web-app");
    await user.click(screen.getByRole("button", { name: /clear all/i }));

    expect(screen.getByRole("dialog")).toHaveTextContent(text);
  });

  it("offers stopped containers in the container filter", async () => {
    getEvents.mockResolvedValue({ data: [] });
    getContainers.mockImplementation(async (includeStopped) => ({
      data: includeStopped ? [{ id: "s1", name: "stopped-app" }] : [],
    }));

    renderWithQueryClient(<EventsPage />);

    expect(
      await screen.findByRole("option", { name: "stopped-app" }),
    ).toBeInTheDocument();
  });

  it("cancels clearing events without calling the API", async () => {
    const user = userEvent.setup();
    getEvents.mockResolvedValue({ data: sampleEvents });

    renderWithQueryClient(<EventsPage />);

    await screen.findByText("web-app");

    await user.click(screen.getByRole("button", { name: /clear all/i }));
    expect(
      screen.getByRole("dialog", { name: "Confirm Clear Events" }),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /^cancel$/i }));

    expect(clearEvents).not.toHaveBeenCalled();
    expect(screen.getByText("web-app")).toBeInTheDocument();
  });

  it("clears all events after confirming the clear action, refreshing the list from local state without refetching", async () => {
    const user = userEvent.setup();
    getEvents.mockResolvedValue({ data: sampleEvents });
    clearEvents.mockResolvedValue({});

    renderWithQueryClient(<EventsPage />);

    await screen.findByText("web-app");
    expect(getEvents).toHaveBeenCalledTimes(1);

    await user.click(screen.getByRole("button", { name: /clear all/i }));
    expect(
      screen.getByRole("dialog", { name: "Confirm Clear Events" }),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /clear all events/i }));

    await waitFor(() => expect(clearEvents).toHaveBeenCalledTimes(1));

    // The component refreshes the list by clearing local state directly,
    // not by calling getEvents() again.
    expect(getEvents).toHaveBeenCalledTimes(1);

    expect(screen.queryByText("web-app")).not.toBeInTheDocument();
    expect(screen.getByText(/no events recorded yet/i)).toBeInTheDocument();
    expect(
      await screen.findByText(/all events cleared successfully/i),
    ).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveClass("alert-success");

    // Clear All is disabled once the list is empty, confirming the
    // rendered state reflects the cleared events, not stale data.
    expect(screen.getByRole("button", { name: /clear all/i })).toBeDisabled();
  });

  it("shows an alert and keeps the events when clearing fails", async () => {
    const user = userEvent.setup();
    getEvents.mockResolvedValue({ data: sampleEvents });
    clearEvents.mockRejectedValue(new Error("clear failed"));

    renderWithQueryClient(<EventsPage />);

    await screen.findByText("web-app");

    await user.click(screen.getByRole("button", { name: /clear all/i }));
    await user.click(screen.getByRole("button", { name: /clear all events/i }));

    expect(
      await screen.findByText(/failed to clear events\. please try again\./i),
    ).toBeInTheDocument();
    // The severity comes from the shared useAlert hook's `variant`.
    expect(screen.getByRole("alert")).toHaveClass("alert-danger");
    expect(screen.getByText("web-app")).toBeInTheDocument();
  });

  it("refetches events when the refresh button is clicked", async () => {
    const user = userEvent.setup();
    getEvents.mockResolvedValue({ data: [] });

    renderWithQueryClient(<EventsPage />);

    await screen.findByText(/no events recorded yet/i);
    expect(getEvents).toHaveBeenCalledTimes(1);

    getEvents.mockResolvedValue({ data: sampleEvents });

    await user.click(screen.getByRole("button", { name: /refresh/i }));

    await screen.findByText("web-app");
    expect(getEvents).toHaveBeenCalledTimes(2);
  });

  describe("filters and limit", () => {
    // Limit and filters only; the third argument is the abort signal.
    const lastCall = () =>
      getEvents.mock.calls[getEvents.mock.calls.length - 1].slice(0, 2);

    const renderPage = async () => {
      getEvents.mockResolvedValue({ data: sampleEvents });
      getContainers.mockResolvedValue({
        data: [
          { id: "abc123", name: "web-app" },
          { id: "def456", name: "db" },
        ],
      });
      renderWithQueryClient(<EventsPage />);
      await screen.findByRole("heading", { name: "web-app" });
      await screen.findByRole("option", { name: "db" });
    };

    it("renders the three controls", async () => {
      await renderPage();

      expect(screen.getByLabelText("Event Type")).toBeInTheDocument();
      expect(screen.getByLabelText("Container")).toBeInTheDocument();
      expect(screen.getByLabelText("Limit")).toBeInTheDocument();
    });

    it("requests limit 50 with no filters by default", async () => {
      await renderPage();

      expect(getEvents).toHaveBeenCalledWith(
        50,
        {
          eventType: "",
          container: "",
        },
        expect.anything(),
      );
      expect(
        screen.queryByRole("button", { name: /clear filters/i }),
      ).not.toBeInTheDocument();
    });

    it("sends event_type when an event type is selected and omits it for All", async () => {
      const user = userEvent.setup();
      await renderPage();

      await user.selectOptions(
        screen.getByLabelText("Event Type"),
        "quarantine",
      );
      await waitFor(() =>
        expect(lastCall()).toEqual([
          50,
          { eventType: "quarantine", container: "" },
        ]),
      );

      await user.selectOptions(screen.getByLabelText("Event Type"), "");
      await waitFor(() =>
        expect(lastCall()).toEqual([50, { eventType: "", container: "" }]),
      );
    });

    it("sends container when a container is selected and omits it for All", async () => {
      const user = userEvent.setup();
      await renderPage();

      await user.selectOptions(screen.getByLabelText("Container"), "db");
      await waitFor(() =>
        expect(lastCall()).toEqual([50, { eventType: "", container: "db" }]),
      );

      await user.selectOptions(screen.getByLabelText("Container"), "");
      await waitFor(() =>
        expect(lastCall()).toEqual([50, { eventType: "", container: "" }]),
      );
    });

    it("sends both filters together", async () => {
      const user = userEvent.setup();
      await renderPage();

      await user.selectOptions(screen.getByLabelText("Event Type"), "restart");
      await user.selectOptions(screen.getByLabelText("Container"), "web-app");

      await waitFor(() =>
        expect(lastCall()).toEqual([
          50,
          { eventType: "restart", container: "web-app" },
        ]),
      );
    });

    it.each([25, 50, 100])("sends limit %i when selected", async (limit) => {
      const user = userEvent.setup();
      await renderPage();

      await user.selectOptions(screen.getByLabelText("Limit"), String(limit));

      await waitFor(() => expect(lastCall()[0]).toBe(limit));
    });

    it("Clear Filters resets filters but keeps the selected limit", async () => {
      const user = userEvent.setup();
      await renderPage();

      await user.selectOptions(screen.getByLabelText("Limit"), "100");
      await user.selectOptions(screen.getByLabelText("Event Type"), "restart");
      await user.selectOptions(screen.getByLabelText("Container"), "db");

      await user.click(screen.getByRole("button", { name: /clear filters/i }));

      expect(screen.getByLabelText("Event Type")).toHaveValue("");
      expect(screen.getByLabelText("Container")).toHaveValue("");
      expect(screen.getByLabelText("Limit")).toHaveValue("100");
      await waitFor(() =>
        expect(lastCall()).toEqual([100, { eventType: "", container: "" }]),
      );
      expect(
        screen.queryByRole("button", { name: /clear filters/i }),
      ).not.toBeInTheDocument();
    });

    it("Refresh preserves the selected controls", async () => {
      const user = userEvent.setup();
      await renderPage();

      await user.selectOptions(screen.getByLabelText("Limit"), "25");
      await user.selectOptions(screen.getByLabelText("Event Type"), "restart");
      await user.selectOptions(screen.getByLabelText("Container"), "db");
      getEvents.mockClear();

      await user.click(screen.getByRole("button", { name: /refresh/i }));

      await waitFor(() =>
        expect(getEvents).toHaveBeenCalledWith(
          25,
          {
            eventType: "restart",
            container: "db",
          },
          expect.anything(),
        ),
      );
    });

    it("the 5-second auto-refresh preserves the selected controls", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
        await renderPage();

        await user.selectOptions(screen.getByLabelText("Limit"), "100");
        await user.selectOptions(
          screen.getByLabelText("Event Type"),
          "restart",
        );
        await user.selectOptions(screen.getByLabelText("Container"), "db");
        await waitFor(() =>
          expect(lastCall()).toEqual([
            100,
            { eventType: "restart", container: "db" },
          ]),
        );

        getEvents.mockClear();
        await vi.advanceTimersByTimeAsync(5000);

        expect(getEvents).toHaveBeenCalledWith(
          100,
          {
            eventType: "restart",
            container: "db",
          },
          expect.anything(),
        );
      } finally {
        vi.useRealTimers();
      }
    });

    it("ignores a stale response that resolves after a newer selection's response", async () => {
      const user = userEvent.setup();
      let resolveStale;
      getEvents.mockResolvedValueOnce({ data: [] });
      getContainers.mockResolvedValue({
        data: [{ id: "abc123", name: "web-app" }],
      });
      renderWithQueryClient(<EventsPage />);
      await screen.findByText(/no events recorded yet/i);

      // Request for the first selection stays pending...
      getEvents.mockImplementationOnce(
        () => new Promise((resolve) => (resolveStale = resolve)),
      );
      await user.selectOptions(
        screen.getByLabelText("Event Type"),
        "quarantine",
      );

      // ...while a newer selection resolves first.
      getEvents.mockResolvedValueOnce({ data: sampleEvents });
      await user.selectOptions(screen.getByLabelText("Event Type"), "restart");
      await screen.findByRole("heading", { name: "web-app" });

      await act(async () => {
        resolveStale({ data: multipleEvents });
      });

      expect(
        screen.getByRole("heading", { name: "web-app" }),
      ).toBeInTheDocument();
      expect(
        screen.queryByRole("heading", { name: "cache" }),
      ).not.toBeInTheDocument();
    });

    it("ignores an in-flight poll's response once the selection changes", async () => {
      vi.useFakeTimers();
      try {
        let resolveStale;
        getEvents.mockResolvedValueOnce({ data: [] });
        renderWithQueryClient(<EventsPage />);
        await act(async () => {
          await vi.advanceTimersByTimeAsync(0);
        });

        // The next poll stays pending...
        getEvents.mockImplementationOnce(
          () => new Promise((resolve) => (resolveStale = resolve)),
        );
        await act(async () => {
          await vi.advanceTimersByTimeAsync(5000);
        });

        // Change the selection while that poll is still pending.
        fireEvent.change(screen.getByLabelText("Event Type"), {
          target: { value: "restart" },
        });

        await act(async () => {
          resolveStale({ data: sampleEvents });
        });

        expect(
          screen.queryByRole("heading", { name: "web-app" }),
        ).not.toBeInTheDocument();
      } finally {
        vi.useRealTimers();
      }
    });

    it("does not filter the returned events client-side", async () => {
      const user = userEvent.setup();
      getEvents.mockResolvedValue({ data: multipleEvents });
      renderWithQueryClient(<EventsPage />);
      await screen.findByRole("heading", { name: "cache" });

      await user.selectOptions(screen.getByLabelText("Event Type"), "restart");

      // The mocked API still returns all events; the page shows what it gets.
      await waitFor(() => expect(lastCall()[1].eventType).toBe("restart"));
      expect(screen.getByRole("heading", { name: "db" })).toBeInTheDocument();
      expect(
        screen.getByRole("heading", { name: "cache" }),
      ).toBeInTheDocument();
    });
  });

  it("keeps the controls on screen when a filter changes after the first load failed", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    const user = userEvent.setup();
    getEvents.mockRejectedValueOnce(new Error("backend down"));
    renderWithQueryClient(<EventsPage />);
    await screen.findByText(/failed to load events/i);

    // The next request, for the new filter, stays pending.
    getEvents.mockImplementationOnce(() => new Promise(() => {}));
    await user.selectOptions(screen.getByLabelText("Event Type"), "restart");

    expect(await screen.findByText(/loading events/i)).toBeInTheDocument();
    expect(screen.getByLabelText("Event Type")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /refresh/i })).toBeVisible();
  });

  it("keeps showing the loading state and sends no second request while the first is pending", async () => {
    let resolveFirst;
    getEvents.mockImplementationOnce(
      () => new Promise((resolve) => (resolveFirst = resolve)),
    );

    renderWithQueryClient(<EventsPage />);
    await waitFor(() => expect(getEvents).toHaveBeenCalledTimes(1));

    // The tab becoming visible must not start a second, overlapping request.
    showTab();
    await act(async () => {});
    expect(getEvents).toHaveBeenCalledTimes(1);
    expect(screen.getByText(/loading events/i)).toBeInTheDocument();
    expect(
      screen.queryByText(/no events recorded yet/i),
    ).not.toBeInTheDocument();

    await act(async () => {
      resolveFirst({ data: sampleEvents });
    });
    expect(
      await screen.findByRole("heading", { name: "web-app" }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/loading events/i)).not.toBeInTheDocument();
    expect(getEvents).toHaveBeenCalledTimes(1);
  });

  it("ignores a stale request failure after a newer request succeeds", async () => {
    const user = userEvent.setup();
    const consoleErrorSpy = vi
      .spyOn(console, "error")
      .mockImplementation(() => {});
    let rejectStale;

    getEvents.mockResolvedValueOnce({ data: sampleEvents });

    renderWithQueryClient(<EventsPage />);

    await screen.findByRole("heading", { name: "web-app" });

    // Start an older request that stays pending.
    getEvents.mockImplementationOnce(
      () => new Promise((_, reject) => (rejectStale = reject)),
    );
    await user.click(screen.getByRole("button", { name: /refresh/i }));

    // A newer request succeeds first.
    getEvents.mockResolvedValueOnce({ data: multipleEvents });
    await user.click(screen.getByRole("button", { name: /refresh/i }));

    expect(
      await screen.findByRole("heading", { name: "cache" }),
    ).toBeInTheDocument();

    // The older request fails and must not display an error.
    await act(async () => {
      rejectStale(new Error("stale network error"));
    });

    expect(screen.getByRole("heading", { name: "cache" })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();

    consoleErrorSpy.mockRestore();
  });

  describe("alerts and fallbacks", () => {
    const clearAllEvents = async (user) => {
      await user.click(screen.getByRole("button", { name: /clear all/i }));
      await user.click(
        screen.getByRole("button", { name: /clear all events/i }),
      );
    };

    afterEach(() => {
      vi.useRealTimers();
    });

    it.each([
      ["success", () => clearEvents.mockResolvedValue({}), 7000],
      ["failure", () => clearEvents.mockRejectedValue(new Error("no")), 5000],
    ])(
      "auto-dismisses the %s alert after its timeout",
      async (_name, arrange, timeout) => {
        vi.spyOn(console, "error").mockImplementation(() => {});
        vi.useFakeTimers({ shouldAdvanceTime: true });
        const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
        getEvents.mockResolvedValue({ data: sampleEvents });
        arrange();

        renderWithQueryClient(<EventsPage />);
        await screen.findByText("web-app");
        await clearAllEvents(user);
        expect(await screen.findByRole("alert")).toBeInTheDocument();

        act(() => {
          vi.advanceTimersByTime(timeout + 1);
        });

        await waitFor(() =>
          expect(document.querySelector(".alert-floating")).toBeNull(),
        );
      },
    );

    it("does not let a poll that was in flight restore events after Clear All", async () => {
      const user = userEvent.setup();
      let resolvePoll;
      getEvents.mockResolvedValueOnce({ data: sampleEvents });
      clearEvents.mockResolvedValue({});

      renderWithQueryClient(<EventsPage />);
      await screen.findByText("web-app");

      // A refresh is still pending, and will return the events about to be cleared.
      getEvents.mockImplementationOnce(
        () => new Promise((resolve) => (resolvePoll = resolve)),
      );
      await user.click(screen.getByRole("button", { name: /refresh/i }));
      await waitFor(() => expect(resolvePoll).toBeDefined());

      await clearAllEvents(user);
      await screen.findByText(/no events recorded yet/i);

      await act(async () => {
        resolvePoll({ data: sampleEvents });
        // TanStack Query notifies observers on a timer; let it run, or a
        // restored list would not have rendered yet when we look.
        await new Promise((r) => setTimeout(r, 50));
      });
      expect(screen.queryByText("web-app")).not.toBeInTheDocument();
      expect(screen.getByText(/no events recorded yet/i)).toBeInTheDocument();
    });

    it("dismisses an alert when its close button is clicked", async () => {
      vi.spyOn(console, "error").mockImplementation(() => {});
      const user = userEvent.setup();
      getEvents.mockResolvedValue({ data: sampleEvents });
      clearEvents.mockRejectedValue(new Error("no"));

      renderWithQueryClient(<EventsPage />);
      await screen.findByText("web-app");
      await clearAllEvents(user);
      await screen.findByText(/failed to clear events/i);

      await user.click(screen.getByRole("button", { name: /close alert/i }));

      expect(
        screen.queryByText(/failed to clear events/i),
      ).not.toBeInTheDocument();
    });

    it("logs and carries on when the container list cannot be loaded", async () => {
      const consoleErrorSpy = vi
        .spyOn(console, "error")
        .mockImplementation(() => {});
      getEvents.mockResolvedValue({ data: sampleEvents });
      getContainers.mockRejectedValue(new Error("containers down"));

      renderWithQueryClient(<EventsPage />);

      expect(await screen.findByText("web-app")).toBeInTheDocument();
      await waitFor(() =>
        expect(consoleErrorSpy).toHaveBeenCalledWith(
          "Failed to load containers:",
          expect.any(Error),
        ),
      );
    });

    it("renders events with an unrecognised type and status using fallbacks", async () => {
      getEvents.mockResolvedValue({
        data: [
          {
            ...sampleEvents[0],
            event_type: "mystery",
            status: "weird",
          },
        ],
      });

      renderWithQueryClient(<EventsPage />);

      expect(await screen.findByText("weird")).toHaveClass("bg-secondary");
      expect(document.querySelector(".bi-info-circle")).not.toBeNull();
    });
  });

  it("refetches when the tab becomes visible, not when it becomes hidden", async () => {
    getEvents.mockResolvedValue({ data: sampleEvents });
    renderWithQueryClient(<EventsPage />);
    await screen.findByText("web-app");
    const callsBefore = getEvents.mock.calls.length;

    showTab();
    await waitFor(() =>
      expect(getEvents).toHaveBeenCalledTimes(callsBefore + 1),
    );

    hideTab();
    await act(async () => {});
    expect(getEvents).toHaveBeenCalledTimes(callsBefore + 1);
  });

  it("does not poll while the tab is hidden and resumes when it is visible", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      getEvents.mockResolvedValue({ data: sampleEvents });
      renderWithQueryClient(<EventsPage />);
      await screen.findByText("web-app");

      hideTab();
      getEvents.mockClear();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(15000);
      });
      expect(getEvents).not.toHaveBeenCalled();

      showTab();
      await waitFor(() => expect(getEvents).toHaveBeenCalledTimes(1));
    } finally {
      vi.useRealTimers();
    }
  });

  it("aborts the request in flight when the page unmounts", async () => {
    let signal;
    getEvents.mockImplementationOnce((_limit, _filters, options) => {
      signal = options.signal;
      return new Promise(() => {});
    });

    const { unmount } = renderWithQueryClient(<EventsPage />);
    await waitFor(() => expect(signal).toBeDefined());
    expect(signal.aborted).toBe(false);

    unmount();

    await waitFor(() => expect(signal.aborted).toBe(true));
  });
});
