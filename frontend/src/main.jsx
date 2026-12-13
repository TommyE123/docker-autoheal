import React from "react";
import ReactDOM from "react-dom/client";
import { BrowserRouter } from "react-router";
import { QueryClientProvider } from "@tanstack/react-query";
import { registerSW } from "virtual:pwa-register";
import App from "./App.jsx";
import { createQueryClient } from "./queryClient.js";
import "bootstrap/dist/css/bootstrap.min.css";
import "bootstrap-icons/font/bootstrap-icons.css";
import "./styles/App.css";

const root = ReactDOM.createRoot(document.getElementById("root"));

if (import.meta.env.MODE === "demo") {
  // Public browser demo (GitHub Pages): a mock API instead of the backend and
  // no service worker. The condition is a build-time constant, so production
  // builds drop this branch and never include the demo code.
  // A failed load is reported as an unhandled rejection in the console.
  void import("./demo/index.jsx").then(({ renderDemo }) => renderDemo(root));
} else {
  root.render(
    <React.StrictMode>
      {/* Navigation must not be a transition: React holds every transition
          until pending async actions finish, so a slow save or restart would
          freeze page changes. */}
      <BrowserRouter useTransitions={false}>
        <QueryClientProvider client={createQueryClient()}>
          <App />
        </QueryClientProvider>
      </BrowserRouter>
    </React.StrictMode>,
  );

  // registerType "autoUpdate": a new service worker activates immediately and
  // reloads open pages, so installed clients pick up new frontend builds without
  // clearing caches. The reload can discard unsaved form input; it only happens
  // when a new build has been deployed.
  registerSW({ immediate: true });
}
