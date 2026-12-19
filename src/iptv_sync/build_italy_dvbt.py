"""Build an Italy 'National DVB-T' IPTV playlist whose tvg-ids match public, auto-updated XMLTV guides.

Sources: Free-TV/IPTV (channels), epgshare01 + open-epg.com (EPG).
One link per channel (first listed wins); channels with no guide data in any source are dropped.

Usage:
    uv run build-italy-dvbt                  # writes italy_dvbt.m3u8 in the current directory
    uv run build-italy-dvbt ~/iptv           # writes ~/iptv/italy_dvbt.m3u8
Prints the XMLTV URLs to configure as guide providers (e.g. Jellyfin > Live TV > XMLTV).
"""

import gzip
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

MD_URL = "https://raw.githubusercontent.com/Free-TV/IPTV/refs/heads/master/lists/italy.md"
M3U_URL = "https://raw.githubusercontent.com/Free-TV/IPTV/refs/heads/master/playlists/playlist_italy.m3u8"
EPGSHARE_IT = "https://epgshare01.online/epgshare01/epg_ripper_IT1.xml.gz"
OPEN_EPG_IT = "https://www.open-epg.com/files/italy.xml.gz"
SECTION = "National DVB-T"
GROUP = "Italy - National DVB-T"

# Free-TV tvg-id -> epgshare01 IT1 id, where they differ
EPGSHARE_ALIASES = {
    "GamberoRosso.it": "Gambero.Rosso.HD.it",
    "SuperTennis.it": "SuperTennis.HD.it",
    "DeejayTV.it": "Deejay.TV.it",
    "RadioItaliaTV.it": "Radio.Italia.TV.HD.it",
    "RadioFrecciaTV.it": "RADIOFRECCIA.HD.it",
    "LA7.Cinema.it": "LA7.CINEMA.it",
    "Radio105TV.it": "Radio.105.it",
    "R101TV.it": "R101tv.it",
    "RaiRadio2Visual.it": "RaiRadio2.it",
    "Sportitalia.it": "Sportitalia.HD.it",
}

# Free-TV tvg-id -> (source, id), tried when epgshare01 has no programmes for the channel
OPEN_EPG_FALLBACKS = {
    "TV2000.va": (OPEN_EPG_IT, "TV2000.it"),
    "AlmaTV.it": (OPEN_EPG_IT, "AlmaTV.it"),
    "DonnaTV.it": (OPEN_EPG_IT, "DonnaTv.it"),
    "QVC.it": (OPEN_EPG_IT, "QVC.it"),
    "Radio105TV.it": (OPEN_EPG_IT, "Radio105.it"),
    "RDSSocialTV.it": (OPEN_EPG_IT, "RdsSocialTv.it"),
    "RaiScuola.it": (OPEN_EPG_IT, "RaiScuola.it"),
    "RadioMonteCarloTV.it": (OPEN_EPG_IT, "RadioMonteCarlo.it"),
}


def fetch(url: str) -> bytes:
    """Download a guide or playlist and decompress gzip data."""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = r.read()
    return gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data


def channels_with_programmes(url: str) -> set[str]:
    """Ids of the channels that have at least one <programme> in the XMLTV at `url`."""
    try:
        return {el.get("channel") for el in ET.fromstring(fetch(url)) if el.tag == "programme"}
    except (OSError, EOFError, ET.ParseError) as e:
        print(f"warning: {url}: {e}", file=sys.stderr)
        return set()


def section_entries(md: str, m3u: str, title: str) -> list[tuple[str, str]]:
    """(EXTINF line, url) for the channels of a section of the Free-TV markdown, in list order."""
    body = md.split(f"<h2>{title}</h2>", 1)[1].split("<h2>", 1)[0]
    lines = m3u.splitlines()
    by_url: dict[str, str] = {}
    for i, line in enumerate(lines[:-1]):
        if line.startswith("#EXTINF"):
            by_url.setdefault(lines[i + 1].strip(), line)

    entries = []
    for url in re.findall(r"\[>\]\((\S+?)\)\s*\|", body):
        if (extinf := by_url.get(url)) is None:
            print(f"warning: not in playlist, skipped: {url}", file=sys.stderr)
        else:
            entries.append((extinf, url))
    return entries


def build(out_dir: Path) -> None:
    """Write the national DVB-T playlist and report its guide sources."""
    entries = section_entries(fetch(MD_URL).decode(), fetch(M3U_URL).decode(), SECTION)
    guides = {url: channels_with_programmes(url) for url in (EPGSHARE_IT, OPEN_EPG_IT)}

    rows, seen, used, dropped = [], set(), [], []
    for extinf, url in entries:
        name = extinf.rsplit(",", 1)[-1].strip()
        tvg_id = m[1] if (m := re.search(r'tvg-id="([^"]*)"', extinf)) else ""
        if tvg_id in seen:
            continue
        seen.add(tvg_id)

        candidates = [(EPGSHARE_IT, EPGSHARE_ALIASES.get(tvg_id, tvg_id))]
        if tvg_id in OPEN_EPG_FALLBACKS:
            candidates.append(OPEN_EPG_FALLBACKS[tvg_id])
        match = next(((src, cid) for src, cid in candidates if cid in guides[src]), None)
        if match is None:
            dropped.append(name)
            continue

        src, epg_id = match
        used += [src] if src not in used else []
        extinf = re.sub(r'group-title="[^"]*"', f'group-title="{GROUP}"', extinf)
        extinf = re.sub(r'tvg-id="[^"]*"', f'tvg-id="{epg_id}"', extinf)
        rows.append(f"{extinf}\n{url}")

    out_dir.mkdir(parents=True, exist_ok=True)
    header = f'#EXTM3U x-tvg-url="{",".join(used)}"'
    (out_dir / "italy_dvbt.m3u8").write_text("\n".join([header, *rows]) + "\n", encoding="utf-8")

    print(f"channels written: {len(rows)}")
    print(f"dropped, no guide data ({len(dropped)}): {', '.join(dropped)}")
    print("XMLTV guide URLs:", *used, sep="\n  ")


def main() -> None:
    """Build the playlist in the requested directory or the working directory."""
    build(Path(sys.argv[1]).expanduser() if len(sys.argv) > 1 else Path.cwd())
