#!/usr/bin/env python3
"""Post new USGS M4.5+ earthquakes to a webhook.

Reads the past-hour M4.5+ feed. Each USGS event id is sent at most once.
The first run only records ids that are already in the feed. A failed POST
is retried once and, if it still fails, the id is left unseen so a later
run can try again. Revisions of an id that was already sent are ignored.

Secrets are read from the environment and are never printed:
  QUAKE_WEBHOOK_URL, QUAKE_WEBHOOK_SECRET

Optional:
  QUAKE_TEST_EVENT_ID   send this one event from the USGS detail feed
  QUAKE_SEEN_PATH       seen-id JSON file (default: data/quake-seen.json)
  QUAKE_FEED_URL        override the summary feed (tests)
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

FEED_URL = "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/4.5_hour.geojson"
DETAIL_URL = "https://earthquake.usgs.gov/earthquakes/feed/v1.0/detail/{event_id}.geojson"
DEFAULT_SEEN_PATH = Path("data/quake-seen.json")
RETENTION = timedelta(days=7)
USER_AGENT = "nyanchu-quake-detector/1.0 (+https://github.com/ghantarou-gif/nyanchu)"
EVENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
POST_TIMEOUT_SECONDS = 15
FETCH_TIMEOUT_SECONDS = 30


def retry_pause_seconds() -> float:
    raw = os.environ.get("QUAKE_RETRY_PAUSE_SECONDS", "").strip()
    if not raw:
        return 1.0
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 1.0


class FetchError(Exception):
    """USGS request failed. The message must not contain webhook secrets."""


class _NoRedirect(urllib.request.HTTPErrorProcessor):
    """Return 3xx/4xx/5xx to the caller. Do not follow redirects with the bearer token."""

    def http_response(self, request, response):
        return response

    https_response = http_response


_OPENER = urllib.request.build_opener(_NoRedirect)


def eprint(message: str) -> None:
    print(message, file=sys.stderr)


def iso_from_millis(millis: object) -> str | None:
    try:
        value = float(millis)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    moment = datetime.fromtimestamp(value / 1000.0, tz=timezone.utc)
    millis_part = moment.microsecond // 1000
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{millis_part:03d}Z"


def now_iso() -> str:
    moment = datetime.now(timezone.utc)
    millis_part = moment.microsecond // 1000
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{millis_part:03d}Z"


def build_payload(feature: dict) -> dict:
    props = feature.get("properties") or {}
    alert = props.get("alert")
    if not isinstance(alert, str) or not alert.strip():
        alert = None
    else:
        alert = alert.strip()
    tsunami_raw = props.get("tsunami")
    try:
        tsunami = 1 if int(tsunami_raw) == 1 else 0
    except (TypeError, ValueError):
        tsunami = 0
    event_id = feature.get("id")
    if not isinstance(event_id, str) or not event_id:
        event_id = props.get("code") if isinstance(props.get("code"), str) else ""
    place = props.get("place")
    if place is not None and not isinstance(place, str):
        place = str(place)
    url = props.get("url")
    if url is not None and not isinstance(url, str):
        url = None
    mag = props.get("mag")
    if isinstance(mag, bool) or not isinstance(mag, (int, float)):
        mag = None
    return {
        "source": "usgs",
        "id": event_id,
        "mag": mag,
        "place": place,
        "time_utc": iso_from_millis(props.get("time")),
        "url": url,
        "tsunami": tsunami,
        "alert": alert,
    }


def fetch_json(url: str) -> dict:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        raise FetchError(f"HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise FetchError("connection error") from exc
    except TimeoutError as exc:
        raise FetchError("timeout") from exc
    except OSError as exc:
        raise FetchError("connection error") from exc
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FetchError("response was not valid JSON") from exc
    if not isinstance(parsed, dict):
        raise FetchError("response was not a JSON object")
    return parsed


def as_feature(document: dict, event_id: str) -> dict:
    if document.get("type") == "Feature" and document.get("id"):
        return document
    if document.get("type") == "FeatureCollection":
        features = document.get("features") or []
        if isinstance(features, list):
            for feature in features:
                if isinstance(feature, dict) and feature.get("id") == event_id:
                    return feature
            if len(features) == 1 and isinstance(features[0], dict):
                return features[0]
    raise FetchError("response was not an earthquake feature")


def post_once(webhook_url: str, secret: str, payload: dict) -> tuple[bool, str]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        webhook_url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {secret}",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with _OPENER.open(request, timeout=POST_TIMEOUT_SECONDS) as response:
            response.read()
            if 200 <= response.status < 300:
                return True, f"HTTP {response.status}"
            return False, f"HTTP {response.status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
    except urllib.error.URLError:
        return False, "connection error"
    except TimeoutError:
        return False, "timeout"
    except OSError:
        return False, "connection error"


def deliver(webhook_url: str, secret: str, payload: dict) -> bool:
    event_id = payload.get("id") or "(no id)"
    ok, detail = post_once(webhook_url, secret, payload)
    if ok:
        print(f"Sent {event_id} ({detail})")
        return True
    eprint(f"POST failed for {event_id} ({detail}); retrying once")
    time.sleep(retry_pause_seconds())
    ok, detail = post_once(webhook_url, secret, payload)
    if ok:
        print(f"Sent {event_id} on retry ({detail})")
        return True
    eprint(f"POST failed for {event_id} after 2 attempts ({detail}); will retry next run")
    return False


def state_text(state: dict) -> str:
    events = state.get("events") or {}
    ordered = {
        "initialized": bool(state.get("initialized")),
        "events": {key: events[key] for key in sorted(events)},
    }
    return json.dumps(ordered, indent=2, ensure_ascii=False) + "\n"


def load_state(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        raw = path.read_text(encoding="utf-8")
        parsed = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FetchError(f"{path} is not valid JSON") from exc
    if not isinstance(parsed, dict):
        raise FetchError(f"{path} is not a JSON object")
    events = parsed.get("events", {})
    if not isinstance(events, dict):
        raise FetchError(f"{path} field 'events' must be an object")
    cleaned: dict[str, str] = {}
    for key, value in events.items():
        if not isinstance(key, str):
            raise FetchError(f"{path} has a non-string event id")
        if not isinstance(value, str):
            raise FetchError(f"{path} event {key} has a non-string timestamp")
        cleaned[key] = value
    return {"initialized": bool(parsed.get("initialized")), "events": cleaned}


def save_if_changed(path: Path, state: dict) -> bool:
    text = state_text(state)
    if path.exists():
        try:
            current = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise FetchError(f"could not read {path}") from exc
        if current == text:
            return False
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)
    return True


def parse_stamp(stamp: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def prune(state: dict, now: datetime) -> int:
    cutoff = now - RETENTION
    kept: dict[str, str] = {}
    removed = 0
    for event_id, stamp in state["events"].items():
        when = parse_stamp(stamp)
        if when is not None and when < cutoff:
            removed += 1
            continue
        kept[event_id] = stamp
    state["events"] = kept
    return removed


def remember(state: dict, payload: dict) -> None:
    stamp = payload.get("time_utc")
    if not isinstance(stamp, str) or not stamp:
        stamp = now_iso()
    state["events"][payload["id"]] = stamp


def require_secrets() -> tuple[str, str] | None:
    webhook_url = os.environ.get("QUAKE_WEBHOOK_URL", "").strip()
    secret = os.environ.get("QUAKE_WEBHOOK_SECRET", "").strip()
    missing = []
    if not webhook_url:
        missing.append("QUAKE_WEBHOOK_URL")
    if not secret:
        missing.append("QUAKE_WEBHOOK_SECRET")
    if missing:
        eprint("Missing required secret(s): " + ", ".join(missing) + ".")
        eprint("Add them under Settings → Secrets and variables → Actions.")
        eprint("Secret values are not printed.")
        return None
    parsed = urllib.parse.urlparse(webhook_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        eprint("QUAKE_WEBHOOK_URL must be an absolute http or https URL.")
        eprint("The URL value is not printed.")
        return None
    return webhook_url, secret


def iter_features(feed: dict) -> list[dict]:
    features = feed.get("features")
    if not isinstance(features, list):
        raise FetchError("USGS feed has no feature list")
    return [feature for feature in features if isinstance(feature, dict)]


def stamp_for(payload: dict) -> str:
    stamp = payload.get("time_utc")
    if isinstance(stamp, str) and stamp:
        return stamp
    return now_iso()


def main() -> int:
    secrets = require_secrets()
    if secrets is None:
        return 1
    webhook_url, secret = secrets

    seen_path = Path(os.environ.get("QUAKE_SEEN_PATH", str(DEFAULT_SEEN_PATH)))
    feed_url = os.environ.get("QUAKE_FEED_URL", "").strip() or FEED_URL
    test_event_id = os.environ.get("QUAKE_TEST_EVENT_ID", "").strip()

    try:
        state = load_state(seen_path)
    except FetchError as exc:
        eprint(f"Could not read the seen-id file: {exc}")
        return 1
    if state is None:
        state = {"initialized": False, "events": {}}

    now = datetime.now(timezone.utc)
    pruned = prune(state, now)

    if test_event_id:
        return send_test_event(
            test_event_id, webhook_url, secret, state, seen_path, pruned
        )

    try:
        feed = fetch_json(feed_url)
    except FetchError as exc:
        eprint(f"Failed to fetch the USGS hour feed: {exc}")
        return 1

    try:
        features = iter_features(feed)
    except FetchError as exc:
        eprint(str(exc))
        return 1

    if not state["initialized"]:
        seeded = 0
        for feature in features:
            payload = build_payload(feature)
            if not payload["id"] or payload["id"] in state["events"]:
                continue
            state["events"][payload["id"]] = stamp_for(payload)
            seeded += 1
        state["initialized"] = True
        try:
            save_if_changed(seen_path, state)
        except FetchError as exc:
            eprint(f"Could not write the seen-id file: {exc}")
            return 1
        print(
            f"First run: recorded {seeded} current event id(s) and sent nothing."
        )
        if pruned:
            print(f"Pruned {pruned} event id(s) older than 7 days.")
        return 0

    sent = 0
    failed = 0
    skipped = 0
    for feature in features:
        payload = build_payload(feature)
        event_id = payload["id"]
        if not event_id:
            continue
        if event_id in state["events"]:
            skipped += 1
            continue
        if deliver(webhook_url, secret, payload):
            remember(state, payload)
            sent += 1
        else:
            failed += 1

    try:
        changed = save_if_changed(seen_path, state)
    except FetchError as exc:
        eprint(f"Could not write the seen-id file: {exc}")
        return 1

    print(
        f"Sent {sent} new event(s); skipped {skipped} already-seen id(s); "
        f"failed {failed}; pruned {pruned}; "
        f"seen file {'updated' if changed else 'unchanged'}."
    )
    return 1 if failed else 0


def send_test_event(
    test_event_id: str,
    webhook_url: str,
    secret: str,
    state: dict,
    seen_path: Path,
    pruned: int,
) -> int:
    if not EVENT_ID_RE.fullmatch(test_event_id):
        eprint(
            "test_event_id must be 1–64 characters: letters, digits, '_' or '-'."
        )
        return 1
    detail_url = DETAIL_URL.format(event_id=urllib.parse.quote(test_event_id))
    try:
        document = fetch_json(detail_url)
        feature = as_feature(document, test_event_id)
    except FetchError as exc:
        eprint(f"Failed to fetch USGS event {test_event_id}: {exc}")
        return 1

    payload = build_payload(feature)
    if not payload["id"]:
        payload["id"] = test_event_id
    print(f"Test delivery for {payload['id']} (seen state ignored).")
    ok = deliver(webhook_url, secret, payload)
    if ok:
        remember(state, payload)
    try:
        changed = save_if_changed(seen_path, state)
    except FetchError as exc:
        eprint(f"Could not write the seen-id file: {exc}")
        return 1
    print(
        f"Test event {'sent' if ok else 'not sent'}; pruned {pruned}; "
        f"seen file {'updated' if changed else 'unchanged'}."
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
