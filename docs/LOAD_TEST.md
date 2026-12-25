# Load test

## Container limited to 1 CPU and 2 GB (2026-12-25)

The production image in Docker on a laptop, with PostgreSQL, S3-compatible storage and a worker. Full SigLIP and COCO gatekeeper, real product detector, three drawn shelf photos per request. All requests completed, with no restarts and about 1.1 GB of memory in use.

| Concurrent | Median s | Slowest s | Per minute |
|---|---|---|---|
| 1 | 4.1 | 4.6 | 14.4 |
| 2 | 10.0 | 10.2 | 12.0 |
| 4 | 14.7 | 19.5 | 12.3 |

Before the inference thread pool was matched to the CPU limit, the same test took a median of 49.5 s for one request and managed about 1 a minute. If a host does not expose its limit, set `ORT_NUM_THREADS` to its CPU count.

On 1 CPU, one request at a time gave the most throughput, so set `MAX_CONCURRENT_ASSESSMENTS=1` there.

## Laptop without a limit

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

- The gatekeeper is most of the cost. A complete assessment takes roughly 4 to 5 seconds, about 12 to 15 a minute.
- Throughput does not rise past 2 at once, so keep `MAX_CONCURRENT_ASSESSMENTS=2` on a machine this size.
- More load only adds waiting. Beyond about 4 at once, use the worker queue (`?async=true`).
- These are laptop processors. Measure again on Render, whose CPUs differ.
