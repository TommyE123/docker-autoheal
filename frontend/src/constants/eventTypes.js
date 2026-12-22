// Single frontend source of truth for event types the backend sends as notifications.
export const EVENT_TYPES = [
  { value: "restart", label: "Container Restart" },
  { value: "quarantine", label: "Container Quarantine" },
  { value: "unquarantine", label: "Unquarantine" },
  { value: "auto_unquarantine", label: "Auto Unquarantine" },
  { value: "auto_monitor", label: "Auto Monitor" },
];
