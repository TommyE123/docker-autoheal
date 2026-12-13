import { describe, it, expect, vi } from "vitest";
import { render, screen, act } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import ObservabilitySettings from "./ObservabilitySettings";

const config = { log_level: "INFO", prometheus_enabled: false };

describe("ObservabilitySettings", () => {
  it("reports a changed log level to onConfigChange", async () => {
    const user = userEvent.setup();
    const onConfigChange = vi.fn();

    render(
      <ObservabilitySettings
        config={config}
        onConfigChange={onConfigChange}
        onSubmit={vi.fn()}
      />,
    );

    await user.selectOptions(screen.getByLabelText("Log Level"), "DEBUG");

    expect(onConfigChange).toHaveBeenCalledWith({
      ...config,
      log_level: "DEBUG",
    });
  });

  it("enables Prometheus metrics when the checkbox is checked", async () => {
    const user = userEvent.setup();
    const onConfigChange = vi.fn();

    render(
      <ObservabilitySettings
        config={config}
        onConfigChange={onConfigChange}
        onSubmit={vi.fn()}
      />,
    );

    await user.click(screen.getByLabelText("Enable Prometheus Metrics"));

    expect(onConfigChange).toHaveBeenCalledWith({
      ...config,
      prometheus_enabled: true,
    });
  });

  it("disables the save button while pending and sends one request", async () => {
    const user = userEvent.setup();
    let resolve;
    const onSubmit = vi.fn(() => new Promise((done) => (resolve = done)));

    render(
      <ObservabilitySettings
        config={config}
        onConfigChange={vi.fn()}
        onSubmit={onSubmit}
      />,
    );
    const button = screen.getByRole("button", {
      name: /save observability settings/i,
    });

    await user.click(button);
    expect(button).toBeDisabled();
    await user.click(button);
    expect(onSubmit).toHaveBeenCalledTimes(1);

    await act(async () => resolve());
    expect(button).toBeEnabled();
  });
});
