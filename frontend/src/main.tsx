import {StrictMode} from "react";
import {createRoot} from "react-dom/client";
import App from "./App";
import {registerGlobalDeviceManagerMount} from "./DeviceManagerApp";
import "./index.css";

registerGlobalDeviceManagerMount();

const container = document.getElementById("hubRoot") || document.getElementById("root");
if (container) {
  createRoot(container).render(
    <StrictMode>
      <App />
    </StrictMode>,
  );
}
