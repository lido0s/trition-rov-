# Phase 3 Design Notes ? Payloads and Camera Streaming

## R26 ? MNFLTY Bridge Transport & Resilience
* **Transport choice (TCP):** The MNFLTY bridge uses TCP between the GCS client and bottomside bridge so actuator and pump commands (`MSG <seq> <payload_id> <action_id> <value>`) and `OK`/`ERR` acknowledgments are delivered reliably and in order over the tether without silent packet loss or out-of-order state toggles.
* **Multi-client & serial handling:** The bridge accepts concurrent network clients, logs all transmitted/received frames and replies, and automatically reopens the PySerial connection if the microcontroller disconnects or resets, paired with GCS-side reconnect backoff and periodic heartbeats (R27).

## R31 ? Camera Streaming Transport & Encoding
* **Transport & encoding choice (Length-prefixed JPEG over TCP):** Each frame is JPEG-encoded on the camera source and framed with a fixed binary header (`TRV1` magic, `cam_id`, `seq`, `timestamp_ms`, `width`, `height`, and 32-bit payload length) over TCP.
* **Why over alternatives:**
  * *Versus JPEG-over-UDP:* Avoids IP fragment loss on larger frames and removes manual multi-datagram reassembly complexity while keeping frame sizes compact via JPEG compression.
  * *Versus raw/uncompressed frames:* JPEG keeps tether bandwidth practical across up to four simultaneous cameras (`MAX_CAMERAS = 4`).
  * *Versus MJPEG HTTP / RTP+GStreamer:* Custom length-prefixed framing has minimal overhead, deterministic `seq` and `timestamp_ms` metadata for FPS/latency tracking, and no heavy external media-pipeline dependencies during core GCS testing.
* **Latency & health control (R30 & R32):** Frames are received in a background `ThreadService` (`VideoReceiverService`), bounded per-camera queues (`max_queued_per_cam`) drop stale queued frames rather than accumulating latency, and status events transition cameras to `OFFLINE` after `offline_timeout` and recover automatically when new frames arrive.
