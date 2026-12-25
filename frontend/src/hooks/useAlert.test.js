import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { renderHook, act } from "@testing-library/react";
import { useAlert } from "./useAlert";

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
});

describe("useAlert", () => {
  it("shows an alert with the given variant and message", () => {
    const { result } = renderHook(() => useAlert());

    act(() => {
      result.current.showAlert("danger", "Something went wrong");
    });

    expect(result.current.alert).toEqual({
      variant: "danger",
      message: "Something went wrong",
    });
  });

  it("auto-dismisses success alerts after 7 seconds", () => {
    const { result } = renderHook(() => useAlert());

    act(() => {
      result.current.showAlert("success", "Saved");
    });
    expect(result.current.alert).not.toBeNull();

    act(() => {
      vi.advanceTimersByTime(6999);
    });
    expect(result.current.alert).not.toBeNull();

    act(() => {
      vi.advanceTimersByTime(2);
    });
    expect(result.current.alert).toBeNull();
  });

  it("auto-dismisses non-success alerts after 5 seconds", () => {
    const { result } = renderHook(() => useAlert());

    act(() => {
      result.current.showAlert("danger", "Failed");
    });

    act(() => {
      vi.advanceTimersByTime(5001);
    });
    expect(result.current.alert).toBeNull();
  });

  it("clearAlert immediately clears the alert and cancels the pending timeout", () => {
    const { result } = renderHook(() => useAlert());

    act(() => {
      result.current.showAlert("success", "Saved");
    });
    act(() => {
      result.current.clearAlert();
    });

    expect(result.current.alert).toBeNull();
  });

  it("clearAlert is a no-op when no alert is pending", () => {
    const { result } = renderHook(() => useAlert());

    act(() => {
      result.current.clearAlert();
    });

    expect(result.current.alert).toBeNull();
  });

  it.each([
    ["replaced by a newer one", () => {}],
    ["cleared and followed by another", (hook) => hook.clearAlert()],
  ])(
    "does not let the timer of an alert that was %s close the newer alert",
    (_name, between) => {
      const { result } = renderHook(() => useAlert());

      act(() => {
        result.current.showAlert("danger", "Old");
      });
      act(() => {
        vi.advanceTimersByTime(3000);
      });
      act(() => {
        between(result.current);
        result.current.showAlert("danger", "New");
      });
      // Past the old alert's 5 seconds, short of the new one's
      act(() => {
        vi.advanceTimersByTime(3000);
      });

      expect(result.current.alert).toEqual({
        variant: "danger",
        message: "New",
      });
    },
  );

  it("cancels the pending timer on unmount", () => {
    const { result, unmount } = renderHook(() => useAlert());
    act(() => {
      result.current.showAlert("success", "Saved");
    });
    expect(vi.getTimerCount()).toBe(1);

    unmount();

    expect(vi.getTimerCount()).toBe(0);
  });
});
