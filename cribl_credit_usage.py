#!/usr/bin/env python3
"""
Cribl Stream Credit Usage Reporter
Queries an on-prem Cribl Stream Leader for chargeable ingestion volume (license credits).
Uses /api/v1/system/licenses/usage which returns daily aggregates excluding non-chargeable data.
Default: last 90 days, daily rollups.
"""

import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

try:
    import requests
except ImportError:
    print("ERROR: 'requests' module required. Install with: pip3 install requests")
    sys.exit(1)


def local_tz() -> timezone:
    offset = datetime.now(timezone.utc).astimezone().utcoffset()
    return timezone(offset)


def parse_duration(s: str) -> timedelta:
    """Parse duration string like '90d', '7h30m', '2w', '30s', or plain integer (treated as days)."""
    if s.isdigit():
        return timedelta(days=int(s))

    pattern = re.compile(r'(?:(\d+)w)?(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?')
    m = pattern.fullmatch(s)
    if not m or not any(m.groups()):
        print(f"ERROR: Invalid duration '{s}'. Use formats like: 90d, 2w, 7h30m, 24h, 30m, 60s")
        sys.exit(1)

    weeks = int(m.group(1) or 0)
    days = int(m.group(2) or 0)
    hours = int(m.group(3) or 0)
    minutes = int(m.group(4) or 0)
    seconds = int(m.group(5) or 0)
    return timedelta(weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds)


def parse_granularity(s: str) -> timedelta:
    """Parse granularity: 'day', 'hour', 'week', 'minute', 'second', or duration format."""
    aliases = {
        "week": timedelta(weeks=1), "weeks": timedelta(weeks=1), "w": timedelta(weeks=1),
        "day": timedelta(days=1), "days": timedelta(days=1), "d": timedelta(days=1),
        "hour": timedelta(hours=1), "hours": timedelta(hours=1), "h": timedelta(hours=1),
        "minute": timedelta(minutes=1), "minutes": timedelta(minutes=1), "m": timedelta(minutes=1),
        "second": timedelta(seconds=1), "seconds": timedelta(seconds=1), "s": timedelta(seconds=1),
    }
    if s.lower() in aliases:
        return aliases[s.lower()]
    return parse_duration(s)


def get_bearer_token(base_url: str, username: str, password: str, verify_ssl: bool) -> str:
    resp = requests.post(
        f"{base_url}/api/v1/auth/login",
        json={"username": username, "password": password},
        verify=verify_ssl,
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()["token"]


def query_license_usage(base_url: str, token: str, verify_ssl: bool) -> dict:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    resp = requests.get(
        f"{base_url}/api/v1/system/licenses/usage",
        headers=headers,
        verify=verify_ssl,
        timeout=60,
    )
    resp.raise_for_status()
    return resp.json()


def bytes_to_human(num_bytes: float) -> str:
    for unit in ["B", "KB", "MB", "GB", "TB", "PB"]:
        if abs(num_bytes) < 1024.0:
            return f"{num_bytes:.2f} {unit}"
        num_bytes /= 1024.0
    return f"{num_bytes:.2f} EB"


def bytes_to_gb(num_bytes: float) -> float:
    return num_bytes / (1024**3)


def parse_usage_response(data: dict, tz: timezone, lookback: timedelta) -> list[tuple[datetime, float]]:
    """Parse license usage response into (date, bytes) tuples within the lookback window."""
    now = datetime.now(tz)
    cutoff = now - lookback

    items = data.get("items", [])
    daily_usage = []

    for item in items:
        timestamp = item.get("date") or item.get("timestamp") or item.get("time") or item.get("_time")
        usage_bytes = item.get("bytes") or item.get("usage") or item.get("totalBytes") or item.get("in_bytes", 0)

        if timestamp is None:
            continue

        if isinstance(timestamp, (int, float)):
            if timestamp > 1e12:
                dt = datetime.fromtimestamp(timestamp / 1000, tz=tz)
            else:
                dt = datetime.fromtimestamp(timestamp, tz=tz)
        elif isinstance(timestamp, str):
            try:
                dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00")).astimezone(tz)
            except ValueError:
                continue
        else:
            continue

        if dt >= cutoff:
            daily_usage.append((dt, float(usage_bytes)))

    daily_usage.sort(key=lambda x: x[0])
    return daily_usage


def aggregate_to_granularity(daily_usage: list[tuple[datetime, float]], gran: timedelta, start: datetime) -> list[tuple[datetime, float]]:
    """Roll up daily data into larger buckets if granularity > 1 day."""
    gran_seconds = int(gran.total_seconds())

    if gran_seconds <= 86400:
        return daily_usage

    buckets = {}
    for dt, val in daily_usage:
        bucket_offset = int((dt - start).total_seconds() / gran_seconds)
        bucket_start = start + (gran * bucket_offset)
        if bucket_start not in buckets:
            buckets[bucket_start] = 0.0
        buckets[bucket_start] += val

    return sorted(buckets.items())


def granularity_label(gran: timedelta) -> str:
    total_sec = int(gran.total_seconds())
    if total_sec >= 604800:
        return "week"
    elif total_sec >= 86400:
        return "day"
    elif total_sec >= 3600:
        return "hour"
    elif total_sec >= 60:
        return "minute"
    else:
        return "second"


def format_bucket_time(dt: datetime, gran: timedelta) -> str:
    total_sec = int(gran.total_seconds())
    if total_sec >= 86400:
        return dt.strftime('%Y-%m-%d')
    elif total_sec >= 3600:
        return dt.strftime('%Y-%m-%d %H:%M')
    else:
        return dt.strftime('%Y-%m-%d %H:%M:%S')


def run_report(base_url: str, token: str, verify_ssl: bool, lookback: timedelta, gran: timedelta):
    tz = local_tz()
    now = datetime.now(tz)

    if int(gran.total_seconds()) >= 86400:
        start = now.replace(hour=0, minute=0, second=0, microsecond=0) - lookback + timedelta(days=1)
    else:
        start = now - lookback

    data = query_license_usage(base_url, token, verify_ssl)
    daily_usage = parse_usage_response(data, tz, lookback)

    if int(gran.total_seconds()) < 86400:
        print(f"\n  NOTE: /system/licenses/usage provides daily granularity only.")
        print(f"        Showing daily data regardless of --granularity setting.\n")
        gran = timedelta(days=1)

    usage_data = aggregate_to_granularity(daily_usage, gran, start)
    gran_label = granularity_label(gran)

    print(f"\n{'='*70}")
    print(f"  CHARGEABLE INGESTION USAGE REPORT")
    print(f"  Source: /api/v1/system/licenses/usage (excludes non-chargeable data)")
    print(f"  Range: {start.strftime('%Y-%m-%d')} to {now.strftime('%Y-%m-%d')}")
    print(f"  Granularity: per {gran_label}")
    print(f"  Report generated: {now.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"{'='*70}\n")

    total = 0.0
    if usage_data:
        time_col_width = 20 if int(gran.total_seconds()) < 86400 else 14
        time_header = "Time" if int(gran.total_seconds()) < 86400 else "Date"

        print(f"  {time_header:<{time_col_width}} {'Volume':<18} {'GB':<12}")
        print(f"  {'-'*time_col_width} {'-'*18} {'-'*12}")

        for dt, val in usage_data:
            gb = bytes_to_gb(val)
            ts = format_bucket_time(dt, gran)
            print(f"  {ts:<{time_col_width}} {bytes_to_human(val):<18} {gb:<12.3f}")
            total += val

        total_gb = bytes_to_gb(total)
        print(f"\n  {'TOTAL':<{time_col_width}} {bytes_to_human(total):<18} {total_gb:<12.3f}")
    else:
        print("  No usage data returned for the specified time range.")
        print(f"\n  Raw response (for debugging):\n  {json.dumps(data, indent=2)[:500]}")

    return total


def main():
    parser = argparse.ArgumentParser(
        description="Query Cribl Stream Leader for chargeable credit/ingestion usage",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Duration format:
  Plain integer is treated as days (e.g., 90 = 90 days)
  Compound: 2w, 7d, 24h, 30m, 60s, 1w2d, 7h30m

Granularity:
  week, day (or w, d)
  NOTE: This endpoint provides daily data only. Sub-day granularity is not available.

Non-chargeable data (automatically excluded by this endpoint):
  - Cribl Internal Sources (CriblLogs, CriblMetrics)
  - Datagen sources (test data)
  - Cribl HTTP/TCP inter-worker transfers
  - Dropped bytes / DevNull

Examples:
  # Default (last 90 days, daily):
  %(prog)s --url http://localhost:9000 --user admin --password admin

  # Last 7 days:
  %(prog)s --url http://localhost:9000 --user admin --password admin --range 7d

  # Last 2 weeks, weekly rollup:
  %(prog)s --url http://localhost:9000 --token abc123 --range 2w --granularity week

        """,
    )
    parser.add_argument("--url", default=os.environ.get("CRIBL_URL"),
                        help="Cribl Leader URL (e.g. https://host:9000). Env: CRIBL_URL")
    parser.add_argument("--user", default=os.environ.get("CRIBL_USER"),
                        help="Username for auth. Env: CRIBL_USER")
    parser.add_argument("--password", default=os.environ.get("CRIBL_PASSWORD"),
                        help="Password for auth. Env: CRIBL_PASSWORD")
    parser.add_argument("--token", default=os.environ.get("CRIBL_TOKEN"),
                        help="Bearer token (skip login). Env: CRIBL_TOKEN")
    parser.add_argument("--range", dest="lookback", default="90d",
                        help="Time range to query (default: 90d, max: 90d). Examples: 90, 7d, 2w")
    parser.add_argument("--granularity", "-g", default="day",
                        help="Bucket size (default: day). Options: week, day (or w, d)")
    parser.add_argument("--no-verify-ssl", action="store_true",
                        help="Disable SSL certificate verification")
    parser.add_argument("--json-output", action="store_true",
                        help="Output raw JSON from the API (for debugging)")

    args = parser.parse_args()

    if not args.url:
        parser.error("--url is required (or set CRIBL_URL env var)")

    base_url = args.url.rstrip("/")
    verify_ssl = not args.no_verify_ssl
    lookback = parse_duration(args.lookback)
    gran = parse_granularity(args.granularity)

    if lookback > timedelta(days=90):
        print("WARNING: /system/licenses/usage only provides up to 90 days of data. Clamping to 90d.")
        lookback = timedelta(days=90)

    if args.token:
        token = args.token
    elif args.user and args.password:
        try:
            token = get_bearer_token(base_url, args.user, args.password, verify_ssl)
        except requests.HTTPError as e:
            print(f"ERROR: Authentication failed: {e}")
            sys.exit(1)
    else:
        parser.error("Provide --token or both --user and --password (or set env vars)")

    if args.json_output:
        data = query_license_usage(base_url, token, verify_ssl)
        print(json.dumps(data, indent=2))
        return

    try:
        run_report(base_url, token, verify_ssl, lookback, gran)
    except requests.HTTPError as e:
        print(f"\nERROR: API request failed: {e}")
        if e.response is not None:
            print(f"  Status: {e.response.status_code}")
            print(f"  Body: {e.response.text[:300]}")
        sys.exit(1)
    except requests.ConnectionError as e:
        print(f"\nERROR: Cannot connect to {base_url}: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
