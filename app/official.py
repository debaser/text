"""Official audio: jw.org publishes the daily-text book as one MP3 per month
(in some languages, and not always the whole year at once), with the start and duration of every paragraph. A day's theme and comment
are cut out of it by paragraph id (the page's ``data-pid``). There are no
timings inside a paragraph, so the comment is played whole.

The monthly MP3 is downloaded once, and every clip is kept once cut.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import threading
import time
import uuid
from datetime import date
from pathlib import Path

import httpx
import imageio_ffmpeg
from bs4 import BeautifulSoup

import db
from daily_text import URL_BASE, URL_BASE_ES, URL_BASE_TH, fetch_html

API = "https://b.jw-cdn.org/apis/pub-media/GETPUBMEDIALINKS"
AUDIO_DIR = Path(db.DB_PATH).parent / "official"
THEME, COMMENT = -1, -2    # the ``i`` of the two clips of a day
# our language code -> (jw.org's, the day's page in that language)
SOURCES = {"es": ("S", URL_BASE_ES), "tl": ("TG", URL_BASE), "th": ("SI", URL_BASE_TH)}
RECHECK = 6 * 3600         # how often to look for newly published months
_listings: dict[tuple[str, int], tuple[float, dict[int, dict]]] = {}
_lock = threading.Lock()   # "play all" asks for both at once


def _seconds(clock: str) -> float:
    h, m, s = clock.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def _listing(lang: str, year: int) -> dict[int, dict]:
    """The published MP3s of that year's book, by track; kept for a while."""
    expires, tracks = _listings.get((lang, year), (0, {}))
    if time.time() < expires:
        return tracks
    keep = RECHECK
    try:
        code = SOURCES[lang][0]
        resp = httpx.get(API, timeout=10.0, params={
            "pub": f"es{year % 100:02d}", "langwritten": code, "output": "json"})
        if resp.status_code != 404:            # 404: no such book
            resp.raise_for_status()
        files = resp.json()["files"][code].get("MP3", []) if resp.is_success else []
        tracks = {x["track"]: x for x in files}
    except (httpx.HTTPError, KeyError, ValueError):
        keep = 300                             # jw.org unreachable: ask again soon
    _listings[(lang, year)] = (time.time() + keep, tracks)
    return tracks


def available(day: date, lang: str) -> bool:
    return day.month + 1 in _listing(lang, day.year)   # track 1 is the introduction


def _month(day: date, lang: str) -> tuple[Path, dict[int, tuple[float, float]]]:
    """(the month's MP3, ``{paragraph id: (start, end)}``), downloading both the
    first time. Raises if that month isn't published."""
    name = f"es{day:%y}_{SOURCES[lang][0]}_{day.month:02d}"
    mp3, marks = AUDIO_DIR / f"{name}.mp3", AUDIO_DIR / f"{name}.json"
    if not (mp3.exists() and marks.exists()):
        AUDIO_DIR.mkdir(parents=True, exist_ok=True)
        item = _listing(lang, day.year)[day.month + 1]
        data = httpx.get(item["file"]["url"], timeout=120.0, follow_redirects=True)
        data.raise_for_status()
        if hashlib.md5(data.content).hexdigest() != item["file"]["checksum"]:
            raise ValueError(f"{name}: checksum mismatch")
        paragraphs = {
            m["mepsParagraphId"]: (_seconds(m["startTime"]),
                                   _seconds(m["startTime"]) + _seconds(m["duration"]))
            for m in item["markers"]["markers"]
        }
        mp3.write_bytes(data.content)
        marks.write_text(json.dumps(paragraphs), encoding="utf-8")
    return mp3, {int(k): tuple(v) for k, v in json.loads(marks.read_text("utf-8")).items()}


def _day_pids(day: date, lang: str) -> tuple[int, list[int]]:
    """(theme paragraph id, comment paragraph ids) of the day's page."""
    soup = BeautifulSoup(fetch_html(day, SOURCES[lang][1]), "html.parser")
    node = soup.find_all("div", class_="tabContent")[1]
    theme = int(node.find("p", class_="themeScrp")["data-pid"])
    body = node.find("div", class_="bodyTxt")
    return theme, [int(p["data-pid"]) for p in body.find_all(attrs={"data-pid": True})]


def clip(day: date, lang: str, i: int) -> Path:
    """MP3 of the day's theme (``THEME``) or comment (``COMMENT``), cut from the
    official recording. Raises when it can't be had."""
    out = AUDIO_DIR / f"{day.isoformat()}_{lang}_{i}.mp3"
    if out.exists():
        return out
    with _lock:
        if out.exists():
            return out
        mp3, marks = _month(day, lang)
        theme, comment = _day_pids(day, lang)
        start, end = (marks[theme] if i == THEME
                      else (marks[comment[0]][0], marks[comment[-1]][1]))
        tmp = AUDIO_DIR / f"{uuid.uuid4().hex}.tmp.mp3"
        subprocess.run(
            [imageio_ffmpeg.get_ffmpeg_exe(), "-nostdin", "-v", "error",
             "-ss", f"{start:.3f}", "-t", f"{end - start:.3f}", "-i", str(mp3),
             "-map", "0:a", "-map_metadata", "-1", "-c", "copy", str(tmp)],
            capture_output=True, timeout=60, check=True)
        tmp.replace(out)
    return out
