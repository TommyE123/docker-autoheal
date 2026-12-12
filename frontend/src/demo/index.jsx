// Entry point for the demo build (`vite build --mode demo`) only. main.jsx
// imports this behind `import.meta.env.MODE === "demo"`, so production
// builds don't include any of the demo code.

import React from "react";
import { BrowserRouter } from "react-router";
import { QueryClientProvider } from "@tanstack/react-query";
import App from "../App.jsx";
import { createQueryClient } from "../queryClient.js";
import { createDemoState, createMockFetch } from "./mockApi.js";
import DemoBanner from "./DemoBanner.jsx";

/** Route every API request (services/api.js calls the global fetch) to the demo. */
export function installMockApi(state) {
  globalThis.fetch = createMockFetch(state);
}

/** Cloudflare Web Analytics: page views only, no cookies. Optional. */
export function addAnalytics(token, doc = document) {
  if (!token) return;
  const script = doc.createElement("script");
  script.defer = true;
  script.src = "https://static.cloudflareinsights.com/beacon.min.js";
  script.dataset.cfBeacon = JSON.stringify({ token });
  doc.body.appendChild(script);
}

export function renderDemo(root, env = import.meta.env) {
  installMockApi(createDemoState());
  addAnalytics(env.VITE_CF_ANALYTICS_TOKEN);
  document.title = "Docker Auto-Heal Demo";

  // BASE_URL is the Pages sub-path, e.g. "/docker-autoheal/".
  const basename = (env.BASE_URL ?? "/").replace(/\/$/, "") || "/";
  root.render(
    <React.StrictMode>
      {/* useTransitions={false}: see main.jsx */}
      <BrowserRouter basename={basename} useTransitions={false}>
        <DemoBanner version={env.VITE_DEMO_VERSION || "a development build"} />
        <QueryClientProvider client={createQueryClient()}>
          <App />
        </QueryClientProvider>
      </BrowserRouter>
    </React.StrictMode>,
  );
}
