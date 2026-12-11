#!/usr/bin/env python3
"""Measure public Geo API bbox queries; timings are observational, not thresholds."""

import argparse
import csv
import json
import time
import urllib.error
import urllib.parse
import urllib.request

SCENARIOS = {
    "small": "-0.45,39.4,-0.35,39.5",
    "medium": "-10,35,5,45",
    "world": "-180,-90,180,90",
}


def summarize(scenario, bbox, simplify, status, duration_ms, body):
    try:
        payload = json.loads(body)
        features = payload.get("features", [])
        feature_count = len(features) if isinstance(features, list) else None
        next_cursor = bool(payload.get("next_cursor"))
    except (ValueError, AttributeError):
        feature_count, next_cursor = None, None
    return {
        "scenario": scenario,
        "bbox": bbox,
        "simplify": simplify,
        "status": status,
        "duration_ms": round(duration_ms, 3),
        "response_bytes": len(body),
        "feature_count": feature_count,
        "has_next_cursor": next_cursor,
    }


def run(base_url, slug, timeout, simplify, limit=100, precision=9):
    rows = []
    for scenario, bbox in SCENARIOS.items():
        query = urllib.parse.urlencode(
            {
                "bbox": bbox,
                "limit": limit,
                "precision": precision,
                "simplify": simplify,
            }
        )
        path_slug = urllib.parse.quote(slug, safe="")
        url = f"{base_url.rstrip('/')}/api/v1/layers/{path_slug}/features?{query}"
        started = time.perf_counter()
        status, body = None, b""
        try:
            with urllib.request.urlopen(url, timeout=timeout) as response:
                status, body = response.status, response.read()
        except urllib.error.HTTPError as error:
            status, body = error.code, error.read()
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            body = str(error).encode()
        row = summarize(
            scenario,
            bbox,
            simplify,
            status,
            (time.perf_counter() - started) * 1000,
            body,
        )
        row.update(limit=limit, precision=precision)
        rows.append(row)
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "base_url", help="Development/staging base URL; do not use production"
    )
    parser.add_argument("slug", help="Public layer slug")
    parser.add_argument(
        "--timeout", type=float, default=15.0, help="Per-request timeout seconds"
    )
    parser.add_argument(
        "--simplify",
        type=float,
        default=0.0,
        help="Single simplify value used for all scenarios",
    )
    parser.add_argument(
        "--limit", type=int, default=100, help="Features per page (API default: 100)"
    )
    parser.add_argument(
        "--precision",
        type=int,
        default=9,
        help="GeoJSON coordinate precision (API default: 9)",
    )
    parser.add_argument("--format", choices=("json", "csv"), default="json")
    args = parser.parse_args()
    rows = run(
        args.base_url,
        args.slug,
        args.timeout,
        args.simplify,
        args.limit,
        args.precision,
    )
    if args.format == "json":
        print(json.dumps(rows, indent=2))
    else:
        writer = csv.DictWriter(__import__("sys").stdout, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
    return 0 if all(row["status"] == 200 for row in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
