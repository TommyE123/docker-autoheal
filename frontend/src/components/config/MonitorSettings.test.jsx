import { describe, it, expect, vi } from "vitest";
import { useState } from "react";
import { render, screen, act } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import MonitorSettings from "./MonitorSettings";

const config = {
  interval_seconds: 30,
  label_key: "autoheal",
  label_value: "true",
  include_all: false,
};

function ControlledMonitorSettings({ onConfigChange, onSubmit }) {
  const [current, setCurrent] = useState(config);
  return (
    <MonitorSettings
      config={current}
      onConfigChange={(next) => {
        setCurrent(next);
        onConfigChange(next);
      }}
      onSubmit={onSubmit}
    />
  );
}

describe("MonitorSettings", () => {
  it("reports an updated interval to onConfigChange", async () => {
    const user = userEvent.setup();
    const onConfigChange = vi.fn();

    render(
      <ControlledMonitorSettings
        onConfigChange={onConfigChange}
        onSubmit={vi.fn()}
      />,
    );

    const intervalInput = screen.getByLabelText(
      "Monitoring Interval (seconds)",
    );
    expect(screen.getByLabelText("Label Key")).toBeInTheDocument();
    expect(screen.getByLabelText("Label Value")).toBeInTheDocument();
    expect(
      screen.getByLabelText("Monitor All Containers (ignore label filter)"),
    ).toBeInTheDocument();
    await user.clear(intervalInput);
    await user.type(intervalInput, "60");

    expect(onConfigChange).toHaveBeenLastCalledWith({
      ...config,
      interval_seconds: 60,
    });
  });

  it("calls onSubmit when the form is submitted", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn();

    render(
      <MonitorSettings
        config={config}
        onConfigChange={vi.fn()}
        onSubmit={onSubmit}
      />,
    );

    await user.click(
      screen.getByRole("button", { name: /save monitor settings/i }),
    );

    expect(onSubmit).toHaveBeenCalledTimes(1);
  });

  it("reports label key, label value and include_all changes", async () => {
    const user = userEvent.setup();
    const onConfigChange = vi.fn();

    render(
      <ControlledMonitorSettings
        onConfigChange={onConfigChange}
        onSubmit={vi.fn()}
      />,
    );

    await user.type(screen.getByLabelText("Label Key"), "X");
    expect(onConfigChange).toHaveBeenLastCalledWith({
      ...config,
      label_key: "autohealX",
    });

    await user.type(screen.getByLabelText("Label Value"), "Y");
    expect(onConfigChange).toHaveBeenLastCalledWith({
      ...config,
      label_key: "autohealX",
      label_value: "trueY",
    });

    await user.click(
      screen.getByLabelText("Monitor All Containers (ignore label filter)"),
    );
    expect(onConfigChange).toHaveBeenLastCalledWith({
      ...config,
      label_key: "autohealX",
      label_value: "trueY",
      include_all: true,
    });
  });

  it("disables the save button while pending and sends one request", async () => {
    const user = userEvent.setup();
    let resolve;
    const onSubmit = vi.fn(() => new Promise((done) => (resolve = done)));

    render(
      <MonitorSettings
        config={config}
        onConfigChange={vi.fn()}
        onSubmit={onSubmit}
      />,
    );
    const button = screen.getByRole("button", {
      name: /save monitor settings/i,
    });

    await user.click(button);
    expect(button).toBeDisabled();
    await user.click(button);
    expect(onSubmit).toHaveBeenCalledTimes(1);

    await act(async () => resolve());
    expect(button).toBeEnabled();
  });
});
