import React from "react";
import ReactDOM from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
import App from "./App";
import { BASE } from "./api";
import PortalApp from "./portal/PortalApp";
import { registerServiceWorker } from "./pwa";
import { applyDisplay, loadDisplay } from "./display";
import "./styles.css";

applyDisplay(loadDisplay());

void registerServiceWorker();

// The same build serves the admin panel and the public user portal; the portal
// server sets window.__PORTAL__ (and has none of the admin API anyway).
const isPortal = Boolean((window as unknown as { __PORTAL__?: boolean }).__PORTAL__);

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    {isPortal ? (
      <PortalApp />
    ) : (
      <BrowserRouter basename={BASE || undefined}>
        <App />
      </BrowserRouter>
    )}
  </React.StrictMode>,
);
