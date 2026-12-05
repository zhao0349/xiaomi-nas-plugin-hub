// Modified for Xiaomi NAS Plugin Hub. Called from MIoT PlaylistManager.observeTailLoop
// after more recent samples have been checked for a stable playing stream.
function hubShortTrackWrapped(previous, current, expectedDuration, elapsed) {
  if (!(expectedDuration > 0 && expectedDuration <= 12 && elapsed > 0 && elapsed <= expectedDuration + 1)) {
    return false;
  }
  const tolerance = Math.min(1, expectedDuration / 5);
  if (Math.abs(current.duration - expectedDuration) > tolerance || previous.position > current.duration + tolerance) {
    return false;
  }
  const rewind = previous.position - current.position;
  // For one wrap, elapsed + rewind equals one stream duration. A stalled
  // sample or an ordinary progression cannot satisfy the backward-jump check.
  return rewind >= Math.max(0.5, expectedDuration / 5) &&
    Math.abs(elapsed + rewind - current.duration) <= tolerance;
}
