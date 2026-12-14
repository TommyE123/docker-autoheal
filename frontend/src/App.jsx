import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Routes, Route, Navigate } from "react-router";
import { Container, Toast, ToastContainer } from "react-bootstrap";
import Navigation from "./components/Navigation";
import Dashboard from "./components/Dashboard";
import ContainersPage from "./components/ContainersPage";
import EventsPage from "./components/EventsPage";
import ConfigPage from "./components/ConfigPage";
import NotificationsPage from "./components/NotificationsPage";
import MaintenanceModal from "./components/MaintenanceModal";
import { systemStatusQuery } from "./queries";
import { POLL_INTERVAL_MS } from "./queryClient";
import { enableMaintenanceMode, disableMaintenanceMode } from "./services/api";

function App() {
  const queryClient = useQueryClient();
  const [errorToast, setErrorToast] = useState({ show: false, message: "" });

  // Polled every few seconds. Polling pauses while the tab is hidden and the
  // query refetches when it becomes visible again. A failed poll keeps the
  // last status on screen.
  const statusResult = useQuery({
    ...systemStatusQuery(),
    refetchInterval: POLL_INTERVAL_MS,
  });
  const systemStatus = statusResult.data ?? null;
  const loading = statusResult.isPending;
  // The modal follows the backend's maintenance state
  const showMaintenanceModal = systemStatus?.maintenance_mode ?? false;

  const fetchSystemStatus = () =>
    queryClient.invalidateQueries({ queryKey: ["system-status"] });

  const handleMaintenanceToggle = async () => {
    // React Compiler cannot lower conditionals inside try/catch, so choose
    // the request before the try.
    const toggleMaintenance = systemStatus?.maintenance_mode
      ? disableMaintenanceMode
      : enableMaintenanceMode;

    try {
      await toggleMaintenance();
      await fetchSystemStatus();
    } catch (error) {
      console.error("Failed to toggle maintenance mode:", error);
      setErrorToast({
        show: true,
        message: "Failed to toggle maintenance mode. Please try again.",
      });
    }
  };

  const handleDismissMaintenanceModal = async () => {
    await handleMaintenanceToggle();
  };

  return (
    <div className="app">
      <Navigation systemStatus={systemStatus} />

      <Container
        fluid
        className="py-4"
        style={{
          opacity: systemStatus?.maintenance_mode ? 0.5 : 1,
          pointerEvents: systemStatus?.maintenance_mode ? "none" : "auto",
          transition: "opacity 0.3s ease",
        }}
      >
        <Routes>
          <Route path="/" element={<Navigate to="/containers" replace />} />
          <Route
            path="/containers"
            element={
              <>
                {!loading && systemStatus && (
                  <Dashboard
                    systemStatus={systemStatus}
                    onRefresh={fetchSystemStatus}
                    onMaintenanceToggle={handleMaintenanceToggle}
                  />
                )}
                <ContainersPage />
              </>
            }
          />
          <Route path="/notifications" element={<NotificationsPage />} />
          <Route path="/events" element={<EventsPage />} />
          <Route path="/config" element={<ConfigPage />} />
        </Routes>
      </Container>

      <MaintenanceModal
        show={showMaintenanceModal}
        startTime={systemStatus?.maintenance_start_time}
        onDismiss={handleDismissMaintenanceModal}
      />

      {/* Error Toast Notification */}
      <ToastContainer
        position="top-end"
        className="p-3"
        style={{ zIndex: 9999 }}
      >
        <Toast
          show={errorToast.show}
          onClose={() => setErrorToast({ show: false, message: "" })}
          autohide
          delay={5000}
          bg="danger"
        >
          <Toast.Header>
            <strong className="me-auto">Error</strong>
          </Toast.Header>
          <Toast.Body className="text-white">{errorToast.message}</Toast.Body>
        </Toast>
      </ToastContainer>
    </div>
  );
}

export default App;
