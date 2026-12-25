import { describe, it, expect } from "vitest";
import { useConfigValidation } from "./useConfigValidation";

const baseConfig = {
  monitor: { interval_seconds: 30 },
  restart: {
    cooldown_seconds: 10,
    max_restarts: 3,
    max_restarts_window_seconds: 300,
    backoff: { enabled: false, initial_seconds: 5, multiplier: 2 },
  },
};

describe("useConfigValidation", () => {
  // Each case trips at most one rule, on one side of its threshold.
  const configWith = (interval, restart) => ({
    monitor: { interval_seconds: interval },
    restart: { ...baseConfig.restart, ...restart },
  });

  it.each([
    [
      "cooldown window",
      10,
      { cooldown_seconds: 40, max_restarts_window_seconds: 119 },
      "3 restarts with 40s cooldown",
    ],
    [
      "monitoring window",
      40,
      { max_restarts_window_seconds: 119 },
      "3 monitoring cycles with 40s interval",
    ],
    [
      "short restart window",
      10,
      { max_restarts_window_seconds: 59 },
      "Short restart window",
    ],
    ["short monitoring interval", 4, {}, "Very short monitoring interval"],
    [
      "long monitoring interval",
      301,
      { max_restarts_window_seconds: 1000 },
      "Very long monitoring interval",
    ],
  ])("applies the %s rule past its threshold", (_, interval, restart, text) => {
    const result = useConfigValidation(
      configWith(interval, restart),
    ).validateTimingConfiguration();

    expect(result.isValid).toBe(false);
    expect(result.errors).toEqual([expect.stringContaining(text)]);
    expect(result.suggestions.length).toBeGreaterThan(0);
  });

  const slowBackoff = { initial_seconds: 100, multiplier: 3 };

  it.each([
    [
      "a window equal to restarts times cooldown",
      10,
      { cooldown_seconds: 40, max_restarts_window_seconds: 120 },
    ],
    [
      "a window equal to restarts times interval",
      40,
      { max_restarts_window_seconds: 120 },
    ],
    ["a 60s window", 10, { max_restarts_window_seconds: 60 }],
    ["a 5s interval", 5, {}],
    ["a 300s interval", 300, { max_restarts_window_seconds: 900 }],
    ["disabled backoff", 30, { backoff: { ...slowBackoff, enabled: false } }],
    [
      "a backoff that does not grow",
      30,
      { backoff: { ...slowBackoff, enabled: true, multiplier: 1 } },
    ],
  ])("accepts %s", (_, interval, restart) => {
    const { validateTimingConfiguration } = useConfigValidation(
      configWith(interval, restart),
    );

    expect(validateTimingConfiguration().errors).toEqual([]);
  });

  it("reports no errors for a well-formed configuration", () => {
    const { validateTimingConfiguration } = useConfigValidation(baseConfig);

    const result = validateTimingConfiguration();

    expect(result.isValid).toBe(true);
    expect(result.errors).toHaveLength(0);
  });

  it("warns when exponential backoff would exceed the restart window", () => {
    const config = {
      monitor: { interval_seconds: 5 },
      restart: {
        cooldown_seconds: 5,
        max_restarts: 5,
        max_restarts_window_seconds: 60,
        backoff: { enabled: true, initial_seconds: 30, multiplier: 3 },
      },
    };
    const { validateTimingConfiguration } = useConfigValidation(config);

    const result = validateTimingConfiguration();

    expect(result.isValid).toBe(false);
    expect(result.errors.some((e) => e.includes("prevent quarantine"))).toBe(
      true,
    );
  });

  it("applies the backoff cap when estimating the time for repeated restarts", () => {
    const backoff = { enabled: true, initial_seconds: 30, multiplier: 3 };
    const restart = {
      cooldown_seconds: 5,
      max_restarts: 5,
      max_restarts_window_seconds: 300,
    };
    const uncapped = useConfigValidation({
      monitor: { interval_seconds: 5 },
      restart: { ...restart, backoff },
    }).validateTimingConfiguration();
    const capped = useConfigValidation({
      monitor: { interval_seconds: 5 },
      restart: { ...restart, backoff: { ...backoff, max_seconds: 30 } },
    }).validateTimingConfiguration();

    expect(uncapped.isValid).toBe(false);
    expect(capped.isValid).toBe(true);
  });

  it("caps the first backoff delay when the initial delay exceeds the cap", () => {
    const config = {
      monitor: { interval_seconds: 5 },
      restart: {
        cooldown_seconds: 5,
        max_restarts: 5,
        max_restarts_window_seconds: 300,
        backoff: {
          enabled: true,
          initial_seconds: 300,
          multiplier: 3,
          max_seconds: 30,
        },
      },
    };
    const { validateTimingConfiguration } = useConfigValidation(config);

    const result = validateTimingConfiguration();

    expect(result.isValid).toBe(true);
  });

  it("warns, with a safety-margin suggestion, when backoff timing is very tight against the window", () => {
    const config = {
      monitor: { interval_seconds: 5 },
      restart: {
        cooldown_seconds: 10,
        max_restarts: 3,
        max_restarts_window_seconds: 75,
        backoff: { enabled: true, initial_seconds: 5, multiplier: 2 },
      },
    };
    const { validateTimingConfiguration } = useConfigValidation(config);

    const result = validateTimingConfiguration();

    expect(result.errors).toEqual([
      expect.stringContaining("Exponential backoff timing is very tight"),
    ]);
    expect(
      result.suggestions.some((s) => s.includes("increasing window to 104s")),
    ).toBe(true);
  });
});
