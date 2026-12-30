"""Bounded read-only Moonraker queries. No keys, redirects or raw status logging."""

from __future__ import annotations

import http.client
import json
import math
from urllib.parse import quote, urlsplit

LIMIT = 2 * 1024 * 1024
DEFAULT = "http://127.0.0.1:7125"


def _get(url, route, timeout):
    base = urlsplit(url)
    if (
        base.scheme not in ("http", "https")
        or not base.hostname
        or base.username is not None
        or base.query
        or base.fragment
        or base.path not in ("", "/")
        or not 0 < timeout <= 30
    ):
        raise ValueError("Expected a Moonraker origin and a timeout up to 30 seconds")
    connection = (
        http.client.HTTPSConnection if base.scheme == "https" else http.client.HTTPConnection
    )
    client = connection(base.hostname, base.port, timeout=timeout)
    try:
        client.request("GET", "/printer/objects/" + route, headers={"Accept": "application/json"})
        response = client.getresponse()
        if response.status != 200:
            raise ValueError(f"Moonraker responded with HTTP {response.status}")
        body = response.read(LIMIT + 1)
        if len(body) > LIMIT:
            raise ValueError("Moonraker response too large")
        result = json.loads(body)
        if (
            not isinstance(result, dict)
            or "error" in result
            or not isinstance(result.get("result"), dict)
        ):
            raise ValueError("Invalid Moonraker result")
        return result["result"]
    except http.client.HTTPException as exc:
        raise OSError("Moonraker request failed") from exc
    finally:
        client.close()


def query(objects, *, url=DEFAULT, timeout=3.0):
    return query_timed(objects, url=url, timeout=timeout)[1]


def query_timed(objects, *, url=DEFAULT, timeout=3.0):
    """Fetch supported objects together so related status belongs to one query."""
    available = _get(url, "list", timeout).get("objects")
    if not isinstance(available, list) or not all(isinstance(a, str) for a in available):
        raise ValueError("Missing Moonraker object list")
    names = sorted(set(available).intersection(objects))
    if not names:
        raise ValueError("No supported printer objects")
    params = "&".join(quote(name, safe="") for name in names)
    result = _get(url, "query?" + params, timeout)
    eventtime = result.get("eventtime")
    if type(eventtime) not in (int, float) or not 0 <= eventtime < math.inf:
        raise ValueError("Missing Moonraker event time")
    status = result.get("status")
    if not status or not isinstance(status, dict):
        raise ValueError("Missing Moonraker object status")
    filtered = {key: status[key] for key in names if isinstance(status.get(key), dict)}
    if not filtered:
        raise ValueError("No matching object status")
    return eventtime, filtered
