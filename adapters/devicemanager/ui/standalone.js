if (
  typeof document === "undefined" ||
  !document.querySelector ||
  (document.querySelector('meta[name="dm-ui-engine"]') || {}).content !== "react-hyperglass"
) {
  window.DeviceManagerUI.mount(document);
}
