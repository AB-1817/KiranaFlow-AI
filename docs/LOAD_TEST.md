# Load test

Measured on a development laptop (16 logical CPUs, Windows), one server process, three photos per request, default `MAX_CONCURRENT_ASSESSMENTS=2`. **This is not the hosting hardware.** Repeat it on staging before the pilot.

The photos are synthetic, so two runs were needed.

**Full gatekeeper (SigLIP and COCO), requests rejected at stage 1:**

| Concurrent | Median s | Slowest s | Per minute |
|---|---|---|---|
| 1 | 4.4 | 5.1 | 13.5 |
| 2 | 7.5 | 8.2 | 15.8 |
| 4 | 18.9 | 22.0 | 11.8 |
| 8 | 28.3 | 45.6 | 10.5 |

**Rest of the pipeline (real product detector, gatekeeper stubbed to accept), requests completed:**

| Concurrent | Median s | Slowest s | Per minute |
|---|---|---|---|
| 1 | 0.9 | 5.4 | 40 |
| 2 | 1.0 | 1.2 | 115 |
| 4 | 2.3 | 3.1 | 89 |
| 8 | 2.9 | 4.9 | 97 |

No request failed with a server error.

## What this says

- The gatekeeper is most of the cost. A complete assessment should take roughly 5 seconds here, about 10 to 15 a minute.
- Throughput does not rise past 2 at once, so keep `MAX_CONCURRENT_ASSESSMENTS=2`. Try 1 on a single-CPU instance.
- More load only adds waiting. Beyond about 4 at once, use the worker queue (`?async=true`).
- A Render `standard` instance has far less CPU than this laptop. Expect several times the latency.
