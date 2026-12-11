import { createElement } from "react";
import { render } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "../queryClient";

/**
 * Render with a fresh QueryClient per call, so one test's cached data never
 * leaks into the next. Uses the app's own defaults (no retries).
 *
 * This is a `.js` file because the repository's ls-lint rule only allows
 * PascalCase or lowercase names for `.jsx`.
 */
export function renderWithQueryClient(ui, options) {
  const queryClient = createQueryClient();
  const wrapper = ({ children }) =>
    createElement(QueryClientProvider, { client: queryClient }, children);
  return { queryClient, ...render(ui, { wrapper, ...options }) };
}
