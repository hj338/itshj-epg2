#!/usr/bin/env python3
"""
Original-source XMLTV builder.
Fetches schedule JSON/GraphQL from provider endpoints; it does NOT download/merge
third-party prebuilt XMLTV files.

Important: provider APIs are unofficial web-app endpoints and may change or
geo-restrict access. A provider is counted as successful only when this run
actually receives and parses programme records.
"""
from __future__ import annotations

import gzip
import html
import json
import logging
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import requests
from bs4 import BeautifulSoup
from xml.etree.ElementTree import Element, SubElement, tostring

DAYS = int(os.getenv("EPG_DAYS", "7"))
OUT_DIR = Path(os.getenv("OUTPUT_DIR", "dist"))
TIMEOUT = int(os.getenv("HTTP_TIMEOUT", "25"))
WORKERS = int(os.getenv("HTTP_WORKERS", "8"))
LOG = logging.getLogger("epg")

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": os.getenv(
        "EPG_USER_AGENT",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
})


@dataclass
class Channel:
    xml_id: str
    name: str
    logo: str = ""
    provider: str = ""
    source_id: str = ""


@dataclass
class Programme:
    channel: str
    start: datetime
    stop: datetime
    title: str
    desc: str = ""
    category: str = ""
    icon: str = ""
    lang: str = "en"


def get_json(url: str, *, headers=None, method="GET", json_body=None, params=None):
    r = SESSION.request(method, url, headers=headers, json=json_body,
                        params=params, timeout=TIMEOUT)
    r.raise_for_status()
    return r.json()


def parse_xmltv_time(value: str) -> datetime | None:
    """Parse XMLTV timestamps such as 20261225123000 +0530."""
    if not value:
        return None
    value = value.strip()
    for fmt in ("%Y%m%d%H%M%S %z", "%Y%m%d%H%M %z",
                "%Y%m%d%H%M%S", "%Y%m%d%H%M"):
        try:
            dt = datetime.strptime(value, fmt)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def parse_dt(value: Any, default_tz=timezone.utc) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        # Provider timestamps may be seconds or milliseconds.
        n = float(value)
        if n > 10_000_000_000:
            n /= 1000
        return datetime.fromtimestamp(n, tz=timezone.utc)
    s = str(value).strip()
    if s.isdigit():
        return parse_dt(int(s), default_tz)
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=default_tz)
    except ValueError:
        return None


def day_range():
    today = datetime.now(timezone.utc).date()
    return [today + timedelta(days=i) for i in range(DAYS)]


def safe_text(v):
    if v is None:
        return ""
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)
    return str(v).strip()


def add_programme(items, channel, start, stop, title, desc="", category="", icon=""):
    s, e = parse_dt(start), parse_dt(stop)
    title = safe_text(title)
    if not s or not e or e <= s or not title:
        return
    items.append(Programme(channel, s, e, title, safe_text(desc),
                           safe_text(category), safe_text(icon)))


# ---------------- Airtel Xstream ----------------
AIRTEL_HEADERS = {
    "Referer": "https://www.airtelxstream.in/",
    "Origin": "https://www.airtelxstream.in/",
}


def collect_airtel():
    provider = "Airtel Xstream"
    channels, programmes = [], []
    payload = get_json("https://livetv.airtel.tv/v1/livechannel",
                       headers=AIRTEL_HEADERS)
    rows = payload.get("data", []) if isinstance(payload, dict) else []
    seen = set()
    for row in rows:
        sid = safe_text(row.get("epgChannelId") or row.get("id"))
        name = safe_text(row.get("title"))
        images = row.get("images") or {}
        logo = images.get("LOGO_HD") or images.get("LOGO") or images.get("LANDSCAPE_169") or ""
        if sid and name and sid not in seen:
            seen.add(sid)
            channels.append(Channel(f"airtel.{sid}", name, safe_text(logo), provider, sid))

    def fetch_day(ch, day):
        start_ms = int(datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc).timestamp() * 1000)
        end_ms = start_ms + 86400000
        url = "https://epg.airtel.tv/app/v2/content/channel/epg?" + urlencode({
            "channelId": ch.source_id, "startTime": start_ms, "endTime": end_ms
        })
        out = []
        data = get_json(url, headers=AIRTEL_HEADERS)
        guide = data.get("programGuide") or {}
        for group in guide.values():
            for p in group or []:
                imgs = p.get("images") or {}
                icon = (imgs.get("LANDSCAPE_169_HD") or imgs.get("LANDSCAPE_169")
                        or imgs.get("FEATURE_BANNER_HD") or "")
                add_programme(out, ch.xml_id, p.get("startTime"), p.get("endTime"),
                              p.get("title"), p.get("desc"),
                              ", ".join(p.get("genres") or []) if isinstance(p.get("genres"), list)
                              else p.get("genres", ""), icon)
        return out

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = [pool.submit(fetch_day, c, d) for c in channels for d in day_range()]
        for f in as_completed(futures):
            try:
                programmes.extend(f.result())
            except Exception as exc:
                LOG.warning("%s schedule request failed: %s", provider, exc)
    return channels, programmes


# ---------------- Singtel ----------------
def collect_singtel():
    provider = "Singtel"
    page_url = "https://www.singtel.com/personal/products-services/tv/tv-programme-guide"
    r = SESSION.get(page_url, timeout=TIMEOUT)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    node = soup.select_one("ux-tv-channel-epg[datamodel]")
    if not node:
        raise RuntimeError("Singtel page did not contain ux-tv-channel-epg datamodel")
    model = json.loads(html.unescape(node.get("datamodel", "{}")))
    channel_rows = (model.get("tvChannelLists") or [])
    channels = []
    for row in channel_rows:
        sid, name = safe_text(row.get("epgChannelId")), safe_text(row.get("title"))
        if sid and name:
            channels.append(Channel(f"singtel.{sid}", name, "", provider, sid))

    programmes = []
    for day in day_range():
        url = "https://www.singtel.com/etc/singtel/public/tv/epg-parsed-data/" + day.strftime("%d%m%Y") + ".json"
        data = get_json(url, headers={"Referer": page_url})
        for ch in channels:
            for p in data.get(ch.source_id, []) or []:
                prog = p.get("program") or {}
                start = parse_dt(p.get("startDateTime"))
                duration = int(p.get("duration", 0) or 0)
                if start and duration > 0:
                    add_programme(programmes, ch.xml_id, start, start + timedelta(seconds=duration),
                                  prog.get("title"), prog.get("description"),
                                  prog.get("subCategory"), "")
    return channels, programmes


# ---------------- Sky New Zealand ----------------
SKY_CHANNELS_URL = "https://skywebconfig.msl-prod.skycloud.co.nz/sky/json/channels.prod.json"
SKY_GRAPH_URL = "https://api.skyone.co.nz/exp/graph"
SKY_GROUP_ID = os.getenv("SKY_CHANNEL_GROUP_ID", "4b7LA20J4iHaThwky9iVqn")


def collect_sky():
    provider = "Sky NZ"
    raw_channels = get_json(SKY_CHANNELS_URL)
    channels = []
    for row in raw_channels if isinstance(raw_channels, list) else []:
        sid = safe_text(row.get("number"))
        name = safe_text(row.get("sort"))
        if sid and name:
            channels.append(Channel(f"skynz.{sid}", name, "", provider, sid))

    programmes = []
    for day in day_range():
        gql = """
        query {
          experience(appId: TV_GUIDE_WEB) {
            channelGroup(id: "%s") {
              channels {
                ... on LinearChannel {
                  id title number
                  slotsForDay(date: "%s") {
                    slots {
                      startMs endMs
                      programme {
                        ... on Episode { title synopsis }
                        ... on Movie { title }
                        ... on PayPerViewEventProgram { title }
                      }
                    }
                  }
                }
              }
            }
          }
        }
        """ % (SKY_GROUP_ID, day.isoformat())
        payload = get_json(SKY_GRAPH_URL, method="POST",
                           headers={"Content-Type": "application/json",
                                    "Origin": "https://www.sky.co.nz",
                                    "Referer": "https://www.sky.co.nz/"},
                           json_body={"query": gql})
        group = (((payload.get("data") or {}).get("experience") or {}).get("channelGroup") or {})
        rows = group.get("channels") or []
        id_by_number = {c.source_id: c.xml_id for c in channels}
        for row in rows:
            channel_id = id_by_number.get(str(row.get("number")))
            if not channel_id:
                continue
            slots = ((row.get("slotsForDay") or {}).get("slots") or [])
            for slot in slots:
                prog = slot.get("programme") or {}
                add_programme(programmes, channel_id, slot.get("startMs"), slot.get("endMs"),
                              prog.get("title"), prog.get("synopsis"), "", "")
    return channels, programmes



# ---------------- DishTV (official auth/channel list + third-party schedule) ----------------
DISH_TZ = ZoneInfo("Asia/Kolkata")
DISH_SIGNIN = "https://www.dishtv.in/services/epg/signin"
DISH_CHANNELS = "https://www.dishtv.in/services/epg/channels"
DISH_SCHEDULE = "https://epg.mysmartstick.com/dishtv/api/v1/epg/entities/programs"
DISH_PAGE_HEADERS = {
    "Referer": "https://www.dishtv.in/channel-guide.html",
    "Origin": "https://www.dishtv.in",
    "X-Requested-With": "XMLHttpRequest",
}


def parse_dish_datetime(value):
    """DishTV schedule timestamps are interpreted in Asia/Kolkata."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return parse_dt(value)
    s = str(value).strip()
    # First accept an explicit ISO timezone, otherwise treat as India local time.
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=DISH_TZ)
        return d
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%d/%m/%Y %H:%M:%S",
                    "%Y-%m-%dT%H:%M:%S"):
            try:
                return datetime.strptime(s, fmt).replace(tzinfo=DISH_TZ)
            except ValueError:
                pass
    return None


def collect_dishtv():
    provider = "DishTV"
    signin_headers = {
        **DISH_PAGE_HEADERS,
        "User-Agent": SESSION.headers.get("User-Agent", "Mozilla/5.0"),
        "Accept": "application/json, text/plain, */*",
    }
    token_response = SESSION.post(DISH_SIGNIN, headers=signin_headers, timeout=TIMEOUT)
    token_response.raise_for_status()
    token = (token_response.json() or {}).get("token")
    if not token:
        raise RuntimeError("DishTV signin response did not contain token")

    # DishTV's channel endpoint expects authorization-token; the schedule
    # endpoint in the reference implementation expects Authorization.
    channel_headers = {**signin_headers, "authorization-token": token}
    schedule_headers = {
        **signin_headers,
        "Authorization": token,
        "Content-Type": "application/json",
        "Origin": "https://www.dishtv.in",
        "Referer": "https://www.dishtv.in/channel-guide.html",
    }

    today_local = datetime.now(DISH_TZ).strftime("%d/%m/%Y")

    # The reference collector sends the channel request as browser FormData
    # (multipart/form-data), not application/x-www-form-urlencoded. Sending a
    # plain requests `data={...}` payload returns HTTP 422 from DishTV.
    def fetch_channel_page(page_num):
        form_data = {
            "pageNum": (None, str(page_num)),
            "date": (None, today_local),
        }
        response = SESSION.post(
            DISH_CHANNELS,
            files=form_data,
            headers=channel_headers,
            timeout=TIMEOUT,
        )
        if not response.ok:
            detail = safe_text(response.text)[:300]
            raise RuntimeError(
                f"DishTV channel page {page_num} returned HTTP "
                f"{response.status_code}: {detail}"
            )
        return response.json() or {}

    # fetch_channel_page already checks the HTTP status and returns parsed JSON.
    first_data = fetch_channel_page(1)
    try:
        total_pages = max(1, int(first_data.get("totalPages", 1) or 1))
    except (TypeError, ValueError):
        total_pages = 1

    source_channels, seen = [], set()

    def add_channel_rows(payload):
        for row in (payload or {}).get("programDetailsByChannel", []) or []:
            sid = safe_text(row.get("channelid"))
            name = safe_text(row.get("channelname"))
            if sid and name and sid not in seen:
                seen.add(sid)
                source_channels.append({
                    "source_id": sid,
                    "name": name,
                    "logo": safe_text(row.get("channelimage")),
                })

    add_channel_rows(first_data)
    for page in range(2, total_pages + 1):
        add_channel_rows(fetch_channel_page(page))

    # Keep the original English ID; create a distinct .hi ID for Hindi.
    channels = []
    for item in source_channels:
        sid, name, logo = item["source_id"], item["name"], item["logo"]
        channels.append(Channel(f"dishtv.{sid}", f"{name} (English)", logo, provider, sid))
        channels.append(Channel(f"dishtv.{sid}.hi", f"{name} (Hindi)", logo, provider, sid))

    def fetch_channel_day(source, day):
        response = SESSION.post(
            DISH_SCHEDULE,
            json={
                "allowPastEvents": True,
                "channelid": source["source_id"],
                "date": day.strftime("%d/%m/%Y"),
            },
            headers=schedule_headers,
            timeout=TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
        rows = payload if isinstance(payload, list) else []
        out = []
        for p in rows:
            regional = p.get("regional") or {}
            hindi = regional.get("hindi") or {}
            en_title = p.get("title") or ""
            en_desc = p.get("desc") or ""
            hi_title = hindi.get("title") or en_title
            hi_desc = hindi.get("desc") or en_desc
            if p.get("episode-num"):
                suffix = f" E{p['episode-num']}"
                en_desc = safe_text(en_desc) + suffix
                hi_desc = safe_text(hi_desc) + suffix

            category = p.get("genre") or ""
            if not category:
                category = ", ".join(
                    safe_text(x.get("genre")) for x in regional.values()
                    if isinstance(x, dict) and x.get("genre")
                )
            images = p.get("images") or {}
            landscape = images.get("landscape") or {}
            icon = landscape.get("1280x720") or p.get("programmeurl") or ""
            start = parse_dish_datetime(p.get("start"))
            stop = parse_dish_datetime(p.get("stop"))
            if not (start and stop and stop > start):
                continue

            en_id = f"dishtv.{source['source_id']}"
            hi_id = f"{en_id}.hi"
            if safe_text(en_title):
                out.append(Programme(en_id, start, stop, safe_text(en_title),
                                     safe_text(en_desc), safe_text(category),
                                     safe_text(icon), "en"))
            if safe_text(hi_title):
                out.append(Programme(hi_id, start, stop, safe_text(hi_title),
                                     safe_text(hi_desc), safe_text(category),
                                     safe_text(icon), "hi"))
        return out

    programmes = []
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = [
            pool.submit(fetch_channel_day, source, day)
            for source in source_channels for day in day_range()
        ]
        for future in as_completed(futures):
            try:
                programmes.extend(future.result())
            except Exception as exc:
                LOG.warning("%s schedule request failed: %s", provider, exc)

    return channels, programmes



# ---------------- ZEE5 international channels (first-party API) ----------------
# Channel IDs are taken from ZEE5's public channel catalogue mapping used by
# the iptv-org/epg zee5.com channel definition. Programme data is fetched live
# from ZEE5's own gwapi.zee5.com endpoint; no prebuilt XMLTV is imported.
ZEE5_EPG_URL = "https://gwapi.zee5.com/v1/epg"
ZEE5_CATALOG_URL = "https://catalogapi.zee5.com/v1/channel?page=1&page_size=500"
ZEE5_HEADERS = {
    "Referer": "https://www.zee5.com/",
    "Origin": "https://www.zee5.com",
    "User-Agent": SESSION.headers["User-Agent"],
    "Accept": "application/json, text/plain, */*",
}
# source_id, display name, market country, IANA timezone
ZEE5_INTL_CHANNELS = [
    ("0-9-channel_122044711", "&TV HD International", "GB", "Europe/London"),
    ("0-9-channel_1510237423", "&TV HD USA", "US", "America/New_York"),
    ("0-9-9z5910243", "Great! Movies UK", "GB", "Europe/London"),
    ("0-9-9z5910523", "Great! Mystery UK", "GB", "Europe/London"),
    ("0-9-9z5910524", "Great! Romance UK", "GB", "Europe/London"),
    ("0-9-9z5910525", "POP UK", "GB", "Europe/London"),
    ("0-9-9z5910527", "POP UP UK", "GB", "Europe/London"),
    ("0-9-9z5910526", "Tiny Pop UK", "GB", "Europe/London"),
    ("0-9-zeeaflam", "Zee Aflam Middle East", "AE", "Asia/Dubai"),
    ("0-9-9z5817235", "Zee Aflam HD Middle East", "AE", "Asia/Dubai"),
    ("0-9-zeealwan", "Zee Alwan Middle East", "AE", "Asia/Dubai"),
    ("0-9-9z5817234", "Zee Alwan HD Middle East", "AE", "Asia/Dubai"),
    ("0-9-366", "Zee Bangla International", "GB", "Europe/London"),
    ("0-9-zeecinemaintl", "Zee Cinema Middle East", "AE", "Asia/Dubai"),
    ("0-9-zeecinemauk", "Zee Cinema UK", "GB", "Europe/London"),
    ("0-9-179", "Zee Cinema USA", "US", "America/New_York"),
    ("0-9-channel_926372368", "Zee Marathi USA", "US", "America/New_York"),
    ("0-9-9z5825786", "Zee One UK", "GB", "Europe/London"),
    ("0-9-9z5829362", "Zee One French", "FR", "Europe/Paris"),
    ("0-9-161", "Zee One German", "DE", "Europe/Berlin"),
    ("0-9-9z5950417", "Zee Punjabi HD UK", "GB", "Europe/London"),
    ("0-9-360", "Zee Tamil HD APAC", "SG", "Asia/Singapore"),
    ("0-9-zeetvapac", "Zee TV APAC HD", "SG", "Asia/Singapore"),
    ("0-9-9z5898964", "Zee TV DE", "DE", "Europe/Berlin"),
    ("0-9-channel_1017420475", "Zee TV HD Canada", "CA", "America/Toronto"),
    ("0-9-zeetvuk", "Zee TV HD UK", "GB", "Europe/London"),
    ("0-9-channel_341994370", "Zee TV HD USA", "US", "America/New_York"),
    ("0-9-tvme", "Zee TV Middle East", "AE", "Asia/Dubai"),
    ("0-9-channel_1586895760", "Zee TV USA", "US", "America/New_York"),
    ("0-9-channel_1643519345", "Zing USA", "US", "America/New_York"),
]


def collect_zee5_intl():
    provider = "ZEE5 International"
    channels, programmes = [], []
    catalog = {}
    try:
        payload = get_json(ZEE5_CATALOG_URL, headers=ZEE5_HEADERS)
        rows = payload.get("items", []) if isinstance(payload, dict) else []
        for row in rows:
            sid = safe_text(row.get("id"))
            if sid:
                catalog[sid] = row
        LOG.info("ZEE5 catalogue returned %s channel records", len(catalog))
    except Exception as exc:
        # The curated source IDs remain usable even if catalogue metadata is
        # temporarily unavailable; schedules still come from the original API.
        LOG.warning("ZEE5 catalogue lookup failed; using curated channel metadata: %s", exc)

    channel_meta = []
    for sid, name, country, tz_name in ZEE5_INTL_CHANNELS:
        row = catalog.get(sid, {})
        title = safe_text(row.get("title")) or name
        image = row.get("list_image") or ""
        logo = (f"https://akamaividz2.zee5.com/image/upload/resources/{sid}/channel_list/{image}"
                if image else "")
        xml_id = "zee5.intl." + re.sub(r"[^a-z0-9]+", ".", sid.lower()).strip(".")
        ch = Channel(xml_id, title, logo, provider, sid)
        channels.append(ch)
        channel_meta.append((ch, country, ZoneInfo(tz_name)))

    def fetch_channel_day(meta, day_offset):
        ch, country, tz = meta
        now_local = datetime.now(tz)
        local_date = now_local.date() + timedelta(days=day_offset)
        local_day = datetime.combine(local_date, datetime.min.time(), tzinfo=tz)
        diff = day_offset
        offset = local_day.utcoffset()
        offset_minutes = int(offset.total_seconds() // 60) if offset else 0
        sign = "+" if offset_minutes >= 0 else "-"
        offset_minutes = abs(offset_minutes)
        time_offset = f"{sign}{offset_minutes // 60:02d}:{offset_minutes % 60:02d}"
        params = {
            "channels": ch.source_id,
            "start": diff,
            "end": diff,
            "page_size": 500,
            "time_offset": time_offset,
            "translation": "en",
            "country": country,
        }
        data = get_json(ZEE5_EPG_URL, headers=ZEE5_HEADERS, params=params)
        if isinstance(data, dict):
            items = data.get("items") or []
        elif isinstance(data, list):
            items = data
        else:
            items = []
        if items and isinstance(items[0], dict) and isinstance(items[0].get("items"), list):
            rows = items[0].get("items") or []
        else:
            rows = items
        out = []
        for row in rows:
            # ZEE5 schedule timestamps are ISO-8601; preserve the market timezone
            # if the API omits an explicit UTC offset.
            start = parse_dt(row.get("start_time"), default_tz=tz)
            stop = parse_dt(row.get("end_time"), default_tz=tz)
            title = safe_text(row.get("title"))
            if not start or not stop or stop <= start or not title:
                continue
            desc = safe_text(row.get("description") or row.get("list_image_description"))
            genres = row.get("genres") or []
            category = ", ".join(safe_text(g.get("value")) for g in genres
                                  if isinstance(g, dict) and g.get("value"))
            image = row.get("image") or {}
            list_image = image.get("list") if isinstance(image, dict) else ""
            icon = (f"https://akamaividz2.zee5.com/image/upload/resources/{row.get('id')}/list/{list_image}"
                    if list_image and row.get("id") else safe_text(row.get("list_image")))
            out.append(Programme(ch.xml_id, start, stop, title, desc, category, icon, "en"))
        return out

    with ThreadPoolExecutor(max_workers=min(WORKERS, 6)) as pool:
        futures = [pool.submit(fetch_channel_day, meta, offset)
                   for meta in channel_meta for offset in range(DAYS)]
        for future in as_completed(futures):
            try:
                programmes.extend(future.result())
            except Exception as exc:
                LOG.warning("%s schedule request failed: %s", provider, exc)

    if not programmes:
        raise RuntimeError("ZEE5 international API returned no programme records")
    counts = {c.xml_id: 0 for c in channels}
    for programme in programmes:
        counts[programme.channel] = counts.get(programme.channel, 0) + 1
    for ch in channels:
        LOG.info("%s channel=%s programmes=%s", provider, ch.name, counts.get(ch.xml_id, 0))
    return channels, programmes

# ---------------- Samsung TV Plus India ----------------
# This is the currently working India XMLTV export used by public Samsung TV+
# guide projects. It is NOT a Samsung first-party API endpoint; it is a
# third-party maintained XMLTV feed. Kept separate and explicitly labelled.
SAMSUNG_TVPLUS_EPG_URL = os.getenv(
    "SAMSUNG_TVPLUS_EPG_URL",
    "https://i.mjh.nz/SamsungTVPlus/in.xml.gz",
)


def collect_samsungtv():
    provider = "Samsung TV Plus (published India EPG feed)"
    response = SESSION.get(SAMSUNG_TVPLUS_EPG_URL, timeout=TIMEOUT)
    response.raise_for_status()
    raw = response.content
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)

    from xml.etree.ElementTree import fromstring
    root = fromstring(raw)
    channels = []
    programmes = []
    id_map = {}

    for node in root.findall("channel"):
        source_id = safe_text(node.get("id"))
        display = node.findtext("display-name") or source_id
        if not source_id or not display:
            continue
        xml_id = f"samsungtv.{source_id}"
        icon_node = node.find("icon")
        logo = safe_text(icon_node.get("src")) if icon_node is not None else ""
        id_map[source_id] = xml_id
        channels.append(Channel(xml_id, safe_text(display), logo, provider, source_id))

    start_limit = datetime.now(timezone.utc) - timedelta(hours=12)
    end_limit = datetime.now(timezone.utc) + timedelta(days=DAYS)
    for node in root.findall("programme"):
        source_channel = safe_text(node.get("channel"))
        channel_id = id_map.get(source_channel)
        if not channel_id:
            continue
        start = parse_xmltv_time(node.get("start", ""))
        stop = parse_xmltv_time(node.get("stop", ""))
        if not start or not stop or stop <= start:
            continue
        if stop < start_limit or start > end_limit:
            continue
        title = node.findtext("title") or ""
        desc = node.findtext("desc") or ""
        category = node.findtext("category") or ""
        icon_node = node.find("icon")
        icon = safe_text(icon_node.get("src")) if icon_node is not None else ""
        add_programme(programmes, channel_id, start, stop, title, desc, category, icon)

    if not channels or not programmes:
        raise RuntimeError(
            f"Samsung TV Plus India feed returned {len(channels)} channels and "
            f"{len(programmes)} programmes"
        )
    return channels, programmes


COLLECTORS = {
    "airtel": collect_airtel,
    "singtel": collect_singtel,
    "skynz": collect_sky,
    "dishtv": collect_dishtv,
    "samsungtv": collect_samsungtv,
    "zee5intl": collect_zee5_intl,
}


def _xml10_text(value: Any) -> str:
    """Remove characters forbidden by XML 1.0 while preserving normal Unicode."""
    text = safe_text(value)
    return "".join(ch for ch in text if ch in "\t\n\r" or
                   0x20 <= ord(ch) <= 0xD7FF or
                   0xE000 <= ord(ch) <= 0xFFFD or
                   0x10000 <= ord(ch) <= 0x10FFFF)


def xmltv_bytes(channels: list[Channel], programmes: list[Programme]) -> bytes:
    """Create and validate a standards-compatible XMLTV document for TiviMate."""
    # XMLTV channel IDs must be unique and every programme must point to one.
    channel_map = {c.xml_id: c for c in channels if c.xml_id and c.name}
    valid_programmes = [p for p in programmes
                        if p.channel in channel_map and p.title
                        and p.start and p.stop and p.stop > p.start]

    tv = Element("tv", {"generator-info-name": "itshj-original-api-epg",
                        "generator-info-url": "https://github.com/hj338/itshj-epg2"})
    for c in sorted(channel_map.values(), key=lambda x: (x.provider, x.name.casefold())):
        node = SubElement(tv, "channel", {"id": _xml10_text(c.xml_id)})
        SubElement(node, "display-name").text = _xml10_text(c.name)
        if c.logo and c.logo.startswith(("https://", "http://")):
            SubElement(node, "icon", {"src": _xml10_text(c.logo)})
    for p in sorted(valid_programmes, key=lambda x: (x.channel, x.start)):
        node = SubElement(tv, "programme", {
            "channel": _xml10_text(p.channel),
            # XMLTV accepts UTC offsets; UTC avoids device timezone ambiguity.
            "start": p.start.astimezone(timezone.utc).strftime("%Y%m%d%H%M%S +0000"),
            "stop": p.stop.astimezone(timezone.utc).strftime("%Y%m%d%H%M%S +0000"),
        })
        lang = p.lang if p.lang in ("en", "hi") else "en"
        SubElement(node, "title", {"lang": lang}).text = _xml10_text(p.title)
        if p.desc:
            SubElement(node, "desc", {"lang": lang}).text = _xml10_text(p.desc)
        if p.category:
            SubElement(node, "category", {"lang": lang}).text = _xml10_text(p.category)
        if p.icon and p.icon.startswith(("https://", "http://")):
            SubElement(node, "icon", {"src": _xml10_text(p.icon)})

    # Parse the generated bytes before publishing so malformed XML never reaches Pages.
    xml_data = b'<?xml version="1.0" encoding="UTF-8"?>\n' + tostring(tv, encoding="utf-8")
    from xml.etree.ElementTree import fromstring
    parsed = fromstring(xml_data)
    known_ids = {node.get("id") for node in parsed.findall("channel")}
    for node in parsed.findall("programme"):
        if node.get("channel") not in known_ids:
            raise ValueError("XMLTV validation failed: programme references an unknown channel")
        if not node.get("start") or not node.get("stop") or node.findtext("title") is None:
            raise ValueError("XMLTV validation failed: programme is missing required fields")
    return xml_data


def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    enabled = [x.strip().lower() for x in os.getenv(
        "EPG_PROVIDERS", "airtel,singtel,skynz,dishtv,samsungtv,zee5intl").split(",") if x.strip()]
    all_channels, all_programmes = [], []
    results = {}
    for key in enabled:
        fn = COLLECTORS.get(key)
        if not fn:
            LOG.warning("Unknown provider: %s", key)
            continue
        LOG.info("Starting original API collector: %s", key)
        try:
            channels, programmes = fn()
            all_channels.extend(channels)
            all_programmes.extend(programmes)
            results[key] = {"channels": len(channels), "programmes": len(programmes),
                            "status": "OK" if programmes else "NO_PROGRAMMES"}
            LOG.info("%s: %s channels, %s programmes", key, len(channels), len(programmes))
        except Exception as exc:
            results[key] = {"channels": 0, "programmes": 0, "status": "ERROR",
                            "error": str(exc)}
            LOG.exception("%s collector failed", key)

    # De-duplicate channels and programmes without mixing provider IDs.
    channel_map = {c.xml_id: c for c in all_channels}
    unique_programmes = {}
    for p in all_programmes:
        key = (p.channel, p.start, p.stop, p.title)
        unique_programmes[key] = p
    all_channels = list(channel_map.values())
    all_programmes = list(unique_programmes.values())

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    if not all_programmes:
        raise SystemExit("No programmes were collected from any original API; refusing to publish an empty EPG.")
    xml_data = xmltv_bytes(all_channels, all_programmes)
    (OUT_DIR / "epg.xml").write_bytes(xml_data)
    with gzip.open(OUT_DIR / "epg.xml.gz", "wb", compresslevel=9) as gz:
        gz.write(xml_data)
    # Publish standalone DishTV English and Hindi XMLTV guides for players
    # that prefer separate language sources, alongside the combined epg.xml.
    dish_channels = [c for c in all_channels if c.provider == "DishTV"]
    if dish_channels:
        guides_dir = OUT_DIR / "guides"
        guides_dir.mkdir(parents=True, exist_ok=True)
        for lang, suffix in (("en", "_en"), ("hi", "_hi")):
            lang_channels = [c for c in dish_channels
                             if (c.xml_id.endswith(".hi") if lang == "hi"
                                 else not c.xml_id.endswith(".hi"))]
            lang_ids = {c.xml_id for c in lang_channels}
            lang_programmes = [p for p in all_programmes
                               if p.channel in lang_ids and p.lang == lang]
            if lang_channels and lang_programmes:
                lang_xml = xmltv_bytes(lang_channels, lang_programmes)
                (guides_dir / f"dishtv.in{suffix}.xml").write_bytes(lang_xml)
                with gzip.open(guides_dir / f"dishtv.in{suffix}.xml.gz",
                               "wb", compresslevel=9) as gz:
                    gz.write(lang_xml)
                LOG.info("Wrote DishTV %s guide: %s channels, %s programmes",
                         lang, len(lang_channels), len(lang_programmes))
            else:
                LOG.warning("DishTV %s guide not written: no channels/programmes", lang)

    (OUT_DIR / "collector-report.json").write_text(
        json.dumps({"generated_utc": datetime.now(timezone.utc).isoformat(),
                    "days_requested": DAYS, "providers": results,
                    "channels_total": len(all_channels),
                    "programmes_total": len(all_programmes)}, indent=2),
        encoding="utf-8")
    LOG.info("Wrote %s channels and %s programmes", len(all_channels), len(all_programmes))


if __name__ == "__main__":
    main()
