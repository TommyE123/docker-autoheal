import { render } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "../queryClient";

/**
 * Render with a fresh QueryClient per call, so one test's cached data never
 * leaks into the next. Uses the app's own defaults (no retries).
 */
export function renderWithQueryClient(ui, options) {
  const queryClient = createQueryClient();
  const wrapper = ({ children }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  return { queryClient, ...render(ui, { wrapper, ...options }) };
}
