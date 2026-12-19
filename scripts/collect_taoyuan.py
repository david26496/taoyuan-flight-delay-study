"""Archive the airport's complete legacy feed without decoding it."""
import argparse
import gzip
import hashlib
import re
import sys
import time
import collection_common as common
from collection_common import (
    CollectionError, HTTPRequestError, reject_empty_or_html,
    request_bytes, run_collector, save_snapshot,
)

SOURCE_URL = "https://www.taoyuan-airport.com/uploads/flightx/a_flight_v4.txt"
RECOVERY_MINUTES = (30, 45)


def validate(body, headers):
    reject_empty_or_html(body, headers)
    # Inspect ASCII delimiters/terminal/direction; no decoding or rewriting.
    rows = [row for row in body.splitlines() if row.strip()]
    if not rows or any(not re.match(rb"^[12],[AD],", row) or row.count(b",") < 13 for row in rows):
        raise CollectionError("unexpected a_flight_v4 record structure")


def fetch(log):
    return request_bytes(SOURCE_URL, log, enforce_window=False, validator=validate)[0]


def can_recover(error):
    # Only the observed 520 failure joins empty responses in flight recovery.
    # Other non-200s and malformed bodies retain their existing handling.
    return str(error) == "empty HTTP response" or (
        isinstance(error, HTTPRequestError) and error.status == 520
    )


def with_hourly_recovery(log, hour):
    try:
        return fetch(log)
    except CollectionError as exc:
        if not can_recover(exc):
            raise
        last_error = exc

    for minute in RECOVERY_MINUTES:
        target = hour.replace(minute=minute)
        delay = (target - common.now()).total_seconds()
        if delay <= 0:
            continue
        log.emit("flight_recovery_wait", retry_at=target.isoformat(),
                 reason=str(last_error))
        time.sleep(delay)
        started = common.now()
        if started.replace(minute=0, second=0, microsecond=0) != hour:
            break
        log.emit("flight_recovery_attempt", retry_at=target.isoformat())
        try:
            body = fetch(log)
        except CollectionError as exc:
            if not can_recover(exc):
                raise
            last_error = exc
        else:
            if common.now().replace(minute=0, second=0, microsecond=0) != hour:
                raise CollectionError("same-hour flight recovery expired before save")
            return body
    raise last_error


def collect(log, *, recover_empty=False):
    hour = common.now().replace(minute=0, second=0, microsecond=0) if recover_empty else None
    body = with_hourly_recovery(log, hour) if hour is not None else fetch(log)
    compressed = gzip.compress(body, mtime=0)
    path, collected_at = save_snapshot("taoyuan", "a_flight", "txt.gz", compressed,
                                       enforce_window=False, required_hour=hour)
    log.snapshots.append(path)
    log.emit("snapshot_saved", source_url=SOURCE_URL, http_status=200,
             collected_at=collected_at, path=path, response_size=len(body),
             sha256=hashlib.sha256(compressed).hexdigest(),
             stored_size=len(compressed), content_encoding="gzip",
             source_sha256=hashlib.sha256(body).hexdigest())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recover-empty", action="store_true",
                        help="Retry exhausted empty responses or HTTP 520 at :30 and :45 in the same hour")
    args = parser.parse_args()
    sys.exit(run_collector("taoyuan", lambda log: collect(log, recover_empty=args.recover_empty),
                           enforce_window=False))
