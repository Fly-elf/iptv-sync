"""Read and validate the entire playlist file before connecting to Dispatcharr."""

import tomllib
from pathlib import Path
from typing import Any

_REQUIRED = {"name", "enabled", "user_agent", "first_number"}
_FLAGS = {"enabled", "visible", "probe", "epg_match_names"}
_TABLES = {"epg", "epg_by_id", "epg_by_name", "audio_delay"}
_INDEX = {"mjh", "region", "stream"}


def _text(value):
    return isinstance(value, str) and value.strip() and value.splitlines() == [value]


def _validate(p):
    if unknown := p.keys() - _REQUIRED - _FLAGS - _TABLES - _INDEX - {"m3u"}:
        raise ValueError(f"unknown key {min(unknown)!r}")
    if ("m3u" in p) == ("mjh" in p):
        raise ValueError("specify exactly one of m3u and mjh")
    if "m3u" in p and _INDEX.intersection(p):
        raise ValueError("region and stream require mjh")
    required = _REQUIRED | (_INDEX if "mjh" in p else {"m3u"})
    if missing := required - p.keys():
        raise ValueError(f"missing {min(missing)}")
    for key in required - {"enabled", "first_number"}:
        if not _text(p[key]):
            raise ValueError(f"expected a non-empty string for {key}")
    if type(p["first_number"]) is not int:
        raise ValueError("first_number must be an integer")
    for key in _FLAGS.intersection(p):
        if not isinstance(p[key], bool):
            raise TypeError(f"{key} must be true or false")
    for key in _TABLES:
        if not isinstance(p.setdefault(key, {}), dict):
            raise TypeError(f"{key} must be a table")
    for url, seconds in p["audio_delay"].items():
        if not _text(url) or "{" in url or "}" in url:
            raise ValueError(f"audio_delay.{url!r} must be a non-empty one-line URL without braces")
        if type(seconds) not in (int, float) or not 0 < seconds <= 2.5:
            raise ValueError(f"audio_delay.{url!r} must be a number of seconds above 0 and up to 2.5")
    for name, url in p["epg"].items():
        if not _text(name) or not _text(url):
            raise ValueError("epg requires source names and URLs")
    for key in ("epg_by_id", "epg_by_name"):
        for channel, ref in p[key].items():
            if not isinstance(ref, list) or len(ref) != 2 or not all(_text(v) for v in ref):
                raise ValueError(f"{key}.{channel!r} must be [source, channel ID]")
            if ref[0] not in p["epg"]:
                raise ValueError(f"{key}.{channel!r} names undeclared source {ref[0]!r}")
    p.setdefault("visible", True)
    p.setdefault("probe", True)


def load(path: Path) -> list[dict[str, Any]]:
    """Reject incomplete declarations to avoid accidentally pruning accounts."""
    try:
        with path.open("rb") as file:
            data = tomllib.load(file)
    except OSError:
        raise SystemExit(f"{path}: cannot read playlists file") from None
    except tomllib.TOMLDecodeError as error:
        raise SystemExit(f"{path}: invalid TOML at line {error.lineno}, column {error.colno}") from None
    except UnicodeError:
        raise SystemExit(f"{path}: expected UTF-8") from None
    if unknown := data.keys() - {"playlist"}:
        raise SystemExit(f"{path}: unknown key {min(unknown)!r}")
    playlists = data.get("playlist")
    if not isinstance(playlists, list) or not playlists:
        raise SystemExit(f"{path}: expected at least one [[playlist]]")
    names = set()
    delays = {}
    for i, p in enumerate(playlists, 1):
        if not isinstance(p, dict):
            raise SystemExit(f"{path}: expected [[playlist]] at entry {i}")
        try:
            _validate(p)
            for url, seconds in p["audio_delay"].items():
                if delays.setdefault(url, seconds) != seconds:
                    raise ValueError(f"audio_delay.{url!r} conflicts with an earlier playlist")
        except (ValueError, TypeError) as error:
            raise SystemExit(f"{path}: playlist {i}: {error}") from None
        if p["name"] in names:
            raise SystemExit(f"{path}: duplicate playlist {p['name']!r}")
        names.add(p["name"])
    return playlists
