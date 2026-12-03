// SPDX-License-Identifier: AGPL-3.0-only
package main

import (
	"bufio"
	_ "embed"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"math"
	"os"
	"runtime"
	"time"

	"motion-replay/internal/pixgate"
)

//go:embed source.json
var source json.RawMessage

var mode = "adaptive"

type sample struct {
	Time  *float64 `json:"time_s"`
	Gray  []byte   `json:"gray_base64"`
	Reset bool     `json:"reset"`
}

type decision struct {
	Changed  bool  `json:"changed"`
	Compared bool  `json:"compared"`
	TimeNS   int64 `json:"detector_ns"`
}

func replay(input io.Reader, output io.Writer, level int) error {
	reader := bufio.NewScanner(input)
	writer := json.NewEncoder(output)
	var detector pixgate.HubMotionDetector
	var previous []byte
	last := -1.0
	for reader.Scan() {
		var s sample
		if err := json.Unmarshal(reader.Bytes(), &s); err != nil {
			return err
		}
		var d decision
		if s.Reset {
			detector = pixgate.HubMotionDetector{}
			previous, last = nil, -1
		} else {
			if s.Time == nil || *s.Time < 0 || *s.Time <= last || len(s.Gray) != pixgate.GridW*pixgate.GridH {
				return fmt.Errorf("expected a 160x120 gray frame with an increasing nonnegative time_s")
			}
			d.Compared = last >= 0
			seconds, fraction := math.Modf(*s.Time)
			at := time.Unix(int64(seconds), int64(math.Round(fraction*1e9)))
			started := time.Now()
			if mode == "frame-pair" {
				d.Changed = d.Compared && pixgate.HubFrameChanged(previous, s.Gray, level)
				previous = s.Gray
			} else {
				d.Changed = detector.Changed(s.Gray, at, level)
			}
			d.TimeNS = time.Since(started).Nanoseconds()
			last = *s.Time
		}
		if err := writer.Encode(d); err != nil {
			return err
		}
	}
	return reader.Err()
}

func main() {
	name := flag.String("level", "medium", "low, medium or high")
	version := flag.Bool("version", false, "print detector provenance")
	flag.Parse()
	if *version {
		json.NewEncoder(os.Stdout).Encode(map[string]any{
			"tool": "hub-motion-replay", "bridge_version": "1", "mode": mode, "source": source,
			"go_version": runtime.Version(), "goos": runtime.GOOS, "goarch": runtime.GOARCH,
			"grid_width": pixgate.GridW, "grid_height": pixgate.GridH,
		})
		return
	}
	level := map[string]int{"low": 1, "medium": 2, "high": 3}[*name]
	if level == 0 {
		fmt.Fprintln(os.Stderr, "invalid sensitivity:", *name)
		os.Exit(2)
	}
	if err := replay(os.Stdin, os.Stdout, level); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
