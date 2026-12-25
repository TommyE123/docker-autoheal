import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import Navigation from "./Navigation";

function renderAt(path, systemStatus) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Navigation systemStatus={systemStatus} />
    </MemoryRouter>,
  );
}

describe("Navigation", () => {
  it("marks the nav link matching the current route as active", () => {
    renderAt("/events", null);

    expect(screen.getByRole("link", { name: /events/i })).toHaveClass("active");
    expect(screen.getByRole("link", { name: /containers/i })).not.toHaveClass(
      "active",
    );
  });

  it("shows monitoring status and container counts when systemStatus is available", () => {
    renderAt("/containers", {
      monitoring_active: true,
      docker_connected: true,
      monitored_containers: 3,
      total_containers: 5,
    });

    expect(screen.getByText("Active")).toBeInTheDocument();
    expect(screen.getByText("3/5 monitored")).toBeInTheDocument();
  });

  it.each([
    [true, "success"],
    [false, "danger"],
  ])(
    "colours the badge by the Docker connection (connected: %s)",
    (connected, variant) => {
      renderAt("/containers", {
        monitoring_active: true,
        docker_connected: connected,
        monitored_containers: 3,
        total_containers: 5,
      });

      expect(screen.getByText("Active")).toHaveClass(`bg-${variant}`);
    },
  );

  it("shows Inactive when monitoring is not active", () => {
    renderAt("/containers", {
      monitoring_active: false,
      docker_connected: true,
      monitored_containers: 0,
      total_containers: 5,
    });

    expect(screen.getByText("Inactive")).toBeInTheDocument();
  });

  it("toggles the theme from an accessible button", async () => {
    localStorage.clear();
    renderAt("/containers", null);

    const button = screen.getByRole("button", { name: "Switch to dark mode" });
    expect(button).toHaveAttribute("aria-pressed", "false");

    await userEvent.click(button);

    expect(
      screen.getByRole("button", { name: "Switch to light mode" }),
    ).toHaveAttribute("aria-pressed", "true");
    expect(document.documentElement).toHaveAttribute("data-bs-theme", "dark");
    localStorage.clear();
  });
});
