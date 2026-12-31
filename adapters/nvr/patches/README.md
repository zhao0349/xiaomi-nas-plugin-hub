# Managed MiBee source build

The NVR adapter uses MiBee NVR `v0.15.0-hub.11`, built from the official source
commit `5a6ed9679648d7f9655ddfea55693def9175ebaf` plus `human-archive.patch`.
The patch retains the upstream AGPL-3.0-only license for the modified `internal/`
code. The original upstream release binary does not contain these changes and
cannot satisfy this adapter's binary pin.

Official source:

- <https://github.com/Mi-Bee-Studio/MiBeeNvr/tree/5a6ed9679648d7f9655ddfea55693def9175ebaf>
- <https://github.com/Mi-Bee-Studio/MiBeeNvr/archive/5a6ed9679648d7f9655ddfea55693def9175ebaf.tar.gz>

## Reproduce the executable

Install official Go **1.26.2**, Python 3.11 or later, and Git on the development
machine. Run from this repository, or from a release's `runtime/licenses/source`
directory, which carries the same patch, build script and pin:

```sh
python3 scripts/build_nvr_engine.py --go /path/to/go1.26.2/bin/go --output /tmp/mibee-nvr-arm64 --test
```

The script exports the exact official commit with `git archive`, preserving the
bytes of embedded SVGs on Windows. It verifies and applies the patch, checks
Go module checksums, runs the archive, segment and cleanup regression tests
on the development host and cross-compiles Linux ARM64. It verifies the result
against `adapters/nvr/spec.json` before publishing it. It never connects to a NAS.
`--source-dir /path/to/MiBeeNvr` reuses Git objects while still exporting the
pristine pinned commit; it does not include local changes from that checkout.
`--arch amd64` produces a development executable from the same source for media
integration tests; it is not the ARM64 release artifact and does not use its hash.

The source build deliberately uses MiBee's managed API/recorder process and its
source-tracked static assets. It does not build the upstream web application;
the Hub adapter ships its own complete frontend. CGO is disabled. `-trimpath`,
`-buildvcs=false`, explicit target architecture and the pinned Go version remove
build-directory and local Git-state differences from the executable.
The managed supervisor explicitly sets MiBee's `NVR_ALLOW_EMPTY_UI=1` for this
marked build; without that opt-in, upstream intentionally rejects an empty UI.
The pinned upstream `internal/app/run.go` already imports `time/tzdata`, and that
package is in the executable's dependency graph. Go therefore embeds its IANA
timezone database and can honor the configured NAS timezone even without a
matching system zoneinfo file. Python's timezone handling is configured separately;
it does not inherit the database embedded in the Go executable.

Catalog builds invoke this recipe by default. `NVR_GO_BINARY` selects the exact
Go executable. A hash-verified cached ARM64 artifact may be reused. Alternatively
`--mibee-nvr-bin /tmp/mibee-nvr-arm64` supplies the already-built pinned result.
After hash verification, packaging adds `bin/mibee-nvr.capabilities.json` and the
source reproduction materials. A binary without the capability marker uses the
old archive format and is never reported as supporting human-readable originals.
The offline `--allow-missing-mibee-nvr` option remains a contract-test option,
not a deployable NVR release.

## Changes and boundaries

- Managed RTSP H.264/H.265 cameras can record on picture changes during
  their enabled hours. The sampler decodes complete keyframes from the live
  primary stream with the NAS system's `/usr/bin/ffmpeg`. The minimum sample
  interval is 450 ms at high sensitivity and 900 ms at medium or low.
  Area downsampling averages sensor noise onto a 160 × 120 grayscale grid.
  During widespread exposure or white-balance changes, the detector samples
  separated regions to identify recurring luma shifts. Fixed clock plates
  and thin changing digits can stay in view while a subject is detected on
  the same keyframe. High sensitivity can also match a compact bright or
  dark spot disappearing and reappearing nearby. Low sensitivity requires
  a larger connected change. The fleet runs up to two single-threaded
  decoders at once and admits eight work items including those in flight.
- An event copies the primary video and enabled audio starting at a buffered
  keyframe around ten seconds before the change. Recording continues for
  thirty seconds after the last detected change. Each camera retains up to
  24 MiB of encoded packets and all cameras share 64 MiB. Up to four seconds
  of additional history can supply a playable keyframe at the ten-second
  boundary. Sparse keyframes, startup or a full buffer can shorten pre-roll;
  detection also follows the source keyframe cadence. A reconnect or closed
  schedule discards its history. Changing sensitivity preserves the event and
  its pre-roll. The RTSP recording switch seals the active file and clears
  buffered history while the shared live stream stays connected. Continuous
  mode uses the ordinary recorder directly.
- The managed supervisor sets `NVR_HUB_QUICK_AUDIT_ONLY=1`. Closed segments
  keep their native metadata integrity checks. The periodic full-segment
  FFmpeg audit is disabled in this mode to bound post-recording CPU usage.
- New originals use `01-门口/YYYY-MM-DD/HH时/` and names such as
  `2026-12-01_14-04-01至14-04-30_01-门口_UTC+0800.mp4`.
  Channel numbers stay stable; renamed camera directories remain registered
  aliases. Old archives are read in place and are not renamed in bulk.
- The first video sample selects the date/hour directory. The final timestamp is
  the start time plus the encoded video track duration; audio time and slow
  close/fsync time are not added. Cross-day and offset-change names remain
  unambiguous, and same-second collisions receive `_02`, `_03`, etc.
- Closed originals are published within the same directory without a second
  copy. Linux uses `renameat2(RENAME_NOREPLACE)`; its fallback atomically creates
  a hard link and removes the temporary name. If neither operation is supported,
  publication fails and never substitutes a copy or overwrites an existing file.
- Segment targets follow the NAS's local wall clock and cut on the first eligible
  keyframe. The stream stays connected across a segment boundary. A delayed
  keyframe or reconnect does not shift all later targets.
  The adapter accepts targets of 30 to 600 seconds and defaults to 30 seconds.
  Longer targets delay when the current recording appears as a finalized file.
- New path aliases work with listing, original-path retention and startup orphan
  recovery. Recovery traverses known legacy/new date buckets only for opted-in
  archives, ignores symbolic links and unregistered user trees, and never runs
  as part of a history browsing request. Missing database rows in managed
  archives use an in-process MP4 header parser to recover H.264/H.265, duration
  and sample count. Indexed originals are skipped before stat or media parsing.
  Daily maintenance also checks registered archive directories, including
  earlier names. Sealed originals missing an index row re-enter normal
  retention and disk-pressure processing. Empty date/hour directories from
  earlier days are pruned. The patch does not repair incomplete MP4 temporary
  files after power loss.

- Missing indexed originals survive automatic housekeeping. Reclamation skips
  retained paths across cameras and continues with eligible files.
- The hub requests a single playback playlist by camera, recording ID and time
  range. A retained alias can still play after another index entry for the same
  original is forgotten. Time-range listings keep their upstream archive filter.
- Native playback and maintenance accept up to 16 MiB of MP4 movie metadata
  and 262,144 samples per track. The fragmenter streams media bytes from disk.
  It accepts fragment-plan sidecars up to 256 KiB and rebuilds an unreadable
  sidecar from the original. Linux file identity and change time invalidate
  both sample tables and fragment plans when a storage-pool restore preserves
  the original size and modification time.
- A lightweight `hub-sql` CLI subcommand exposes newline-delimited JSON RPC
  over stdio to Python services (`adapters/nvr/runtime/backend/nvr_sqlite.py`) using the exact
  same embedded `modernc.org/sqlite` driver, standard sidecar `-shm`, and
  embedded `time/tzdata` (`local_clock` UDF) as the recorder engine. The worker
  auto-exits after ~30 seconds idle (`NVR_HUB_SQL_IDLE_MS`) with `GOMEMLIMIT=32MiB`.
- Five targeted upstream stability fixes from `Mi-Bee-Studio/MiBeeNvr` are
  backported onto the pinned `v0.15.0` base without changing `go.mod` or
  `go.sum`: RTSP reconnect backoff stability window (`60s`) with `MinBackoff`
  (`5s`) floor (`#1176`), SQLite variable-limit chunking in
  `BatchGetRecordingAIStatus` (`#1178`), MP4 `stss` sync-sample table emission
  on mux close (`#1373`), a 60-second retired HLS muxer grace window on write-error
  recovery (`#1194`), and `guardedResponseWriter` protection against late
  `gohlslib` writes after client disconnect or timeout (`#1380`).
