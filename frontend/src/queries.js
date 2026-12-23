import { queryOptions } from "@tanstack/react-query";
import {
  getContainers,
  getEvents,
  getQuarantine,
  getSystemStatus,
} from "./services/api";

// Log a failed request and rethrow so the query reports the error. An aborted
// request (the query was cancelled or its component unmounted) is not a failure.
async function load(signal, message, fetcher) {
  try {
    const response = await fetcher();
    return response.data;
  } catch (error) {
    if (!signal.aborted) console.error(message, error);
    throw error;
  }
}

export const eventsQuery = (limit, { eventType, container }) =>
  queryOptions({
    queryKey: ["events", { limit, eventType, container }],
    queryFn: ({ signal }) =>
      load(signal, "Failed to load events:", () =>
        getEvents(limit, { eventType, container }, { signal }),
      ),
  });

export const containersQuery = (includeStopped) =>
  queryOptions({
    queryKey: ["containers", { includeStopped }],
    queryFn: ({ signal }) =>
      load(signal, "Failed to load containers:", () =>
        getContainers(includeStopped, { signal }),
      ),
  });

export const quarantineQuery = () =>
  queryOptions({
    queryKey: ["quarantine"],
    queryFn: ({ signal }) =>
      load(signal, "Failed to load quarantine entries:", () =>
        getQuarantine({ signal }),
      ),
  });

export const systemStatusQuery = () =>
  queryOptions({
    queryKey: ["system-status"],
    queryFn: ({ signal }) =>
      load(signal, "Failed to fetch system status:", () =>
        getSystemStatus({ signal }),
      ),
  });
