import {StrictMode} from "react";
import {createRoot} from "react-dom/client";
import App from "./App";
import "./index.css";
import "./components/PreferenceGroup.css";
import "./components/NotificationBell.css";

const container = document.getElementById("hubRoot") || document.getElementById("root");
if (container) {
  createRoot(container).render(
    <StrictMode>
      <App />
    </StrictMode>,
  );
}
