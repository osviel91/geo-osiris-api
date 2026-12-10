# Geo API bbox benchmark

Run against a development/staging API (never production):

```sh
python tools/benchmark_bbox.py http://localhost:8000 my-layer --timeout 20 --simplify 0
python tools/benchmark_bbox.py http://localhost:8000 my-layer --limit 100 --precision 9 --format csv > bbox.csv
```

The script issues GET requests to `/api/v1/layers/{slug}/features` for fixed
small, medium and world bboxes. `limit` (default 100) and `precision` (default 9)
are sent explicitly; `--simplify` applies one value consistently to every scenario.
Change only `simplify` between comparison runs. JSON and CSV include the request
parameters, status, elapsed milliseconds, response byte length, count of the
current page's `features`, and whether `next_cursor` is non-null. Timing is
observational benchmark data, not a correctness or CI threshold. This tool is
read-only and uses only the public features endpoint.

Example from the automated mocked-response test (not a live measurement):

```json
{"scenario":"small","bbox":"-0.45,39.4,-0.35,39.5","simplify":0.01,"limit":20,"precision":6,"status":200,"duration_ms":0.1,"response_bytes":36,"feature_count":1,"has_next_cursor":false}
```

Duration/byte values above are illustrative, not measurements. No development or
staging API was available during this run; do not treat this example as evidence
of live performance. To collect real output, run the commands above against a
non-production API and save stdout (for CSV, redirect to a file).
