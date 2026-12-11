import { QueryClient } from "@tanstack/react-query";

// How often the polling pages refresh their data.
export const POLL_INTERVAL_MS = 5000;

// A failed poll is retried by the next poll five seconds later, and the
// default of three backoff retries would delay the error by about seven
// seconds. "always" keeps requests going while the browser reports offline, so
// a failure shows as an error instead of a silently paused query.
export const createQueryClient = () =>
  new QueryClient({
    defaultOptions: { queries: { retry: false, networkMode: "always" } },
  });
