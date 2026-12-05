"""Scrape Academy Museum calendar for Screenings and Conversations events."""

import json
import re
from datetime import date, datetime, timedelta

import pytz
import requests
from bs4 import BeautifulSoup
from dateutil.relativedelta import relativedelta

CALENDAR_URL = "https://www.academymuseum.org/calendar"
EVENT_BASE_URL = "https://www.academymuseum.org/en/programs/detail/"
TICKETURE_API = "https://tickets.academymuseum.org/api/events"
TMDB_BASE_URL = "https://api.themoviedb.org/3"
TMDB_API_KEY = "ecc49deb9e28d9a978b54a4321e5c4f1"  # via cinelength.com
PACIFIC = pytz.timezone("America/Los_Angeles")
INCLUDED_TYPES = {"Screenings", "Conversations", "Book Signings"}


def get_date_ranges(today=None, lookahead_days=60):
    """Calculate month-chunked date ranges covering the next N days."""
    if today is None:
        today = date.today()

    start = today + timedelta(days=1)
    end = today + timedelta(days=lookahead_days)

    ranges = []
    cursor = start
    while cursor <= end:
        # End of current month or end of window, whichever comes first
        end_of_month = (cursor + relativedelta(months=1)).replace(day=1) - timedelta(days=1)
        chunk_end = min(end_of_month, end)
        ranges.append((cursor, chunk_end))
        cursor = chunk_end + timedelta(days=1)

    return ranges


def fetch_calendar_page(start_date, end_date):
    """Fetch a calendar page for the given date range."""
    params = {"start": start_date.isoformat(), "end": end_date.isoformat()}
    resp = requests.get(CALENDAR_URL, params=params, timeout=30)
    resp.raise_for_status()
    return resp.text


def extract_events_json(html):
    """Extract the events dictionary from the embedded __NEXT_DATA__ JSON."""
    soup = BeautifulSoup(html, "html.parser")
    script = soup.find("script", id="__NEXT_DATA__")
    if script and script.string:
        data = json.loads(script.string)
        return data.get("props", {}).get("pageProps", {}).get("cfProgramsKeyedByTkId", {})

    # Next.js App Router: data is streamed via self.__next_f.push([1, "<chunk>"])
    # calls. Reassemble the chunks into the RSC payload and decode the object.
    chunks = []
    for script in soup.find_all("script"):
        text = script.string or ""
        if "self.__next_f.push" not in text:
            continue
        for match in re.finditer(r"self\.__next_f\.push\((\[.*\])\)", text, re.DOTALL):
            try:
                arr = json.loads(match.group(1))
            except json.JSONDecodeError:
                continue
            if len(arr) > 1 and isinstance(arr[1], str):
                chunks.append(arr[1])
    payload = "".join(chunks)
    key = '"cfProgramsKeyedByTkId":'
    idx = payload.find(key)
    if idx != -1:
        try:
            obj, _ = json.JSONDecoder().raw_decode(payload, idx + len(key))
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass

    # Fallback: look for cfProgramsKeyedByTkId in any script tag
    for script in soup.find_all("script"):
        if script.string and "cfProgramsKeyedByTkId" in (script.string or ""):
            match = re.search(r'"cfProgramsKeyedByTkId"\s*:\s*(\{.+?\})\s*,\s*"', script.string, re.DOTALL)
            if match:
                return json.loads(match.group(1))

    return {}


def extract_text_from_rich_text(rich_text):
    """Extract plain text from a Contentful rich text JSON structure."""
    if not rich_text or not isinstance(rich_text, dict):
        return ""
    json_data = rich_text.get("json", rich_text)
    if not isinstance(json_data, dict):
        return ""
    return _walk_content(json_data.get("content", []), top_level=True).strip()


def _walk_content(content_list, top_level=False):
    """Recursively walk Contentful rich text content nodes to extract text."""
    parts = []
    for node in content_list:
        if node.get("nodeType") == "text":
            parts.append(node.get("value", ""))
        elif node.get("nodeType") in ("paragraph", "heading-1", "heading-2", "heading-3"):
            text = _walk_content(node.get("content", []))
            if text.strip():
                parts.append(text + "\n")
        elif "content" in node:
            parts.append(_walk_content(node["content"]))
    return "".join(parts)


def parse_metadata(metadata_text):
    """Parse filmMetadata1 text to extract location, time, date, and cost."""
    info = {}
    for line in metadata_text.split("\n"):
        line = line.strip()
        if not line:
            continue
        for field in ["Location", "Time", "Times", "Date", "Dates", "Cost"]:
            pattern = rf"^{field}:\s*(.+)$"
            match = re.match(pattern, line, re.IGNORECASE)
            if match:
                key = "time" if field in ("Time", "Times") else field.lower().rstrip("s")
                info[key] = match.group(1).strip()
                break
    return info


def parse_time_string(time_str, event_date):
    """Parse a time string like '2pm', '7:30pm', 'Noon' into a datetime."""
    time_str = time_str.strip().split(",")[0].split(" and ")[0].strip()
    time_str = time_str.split("–")[0].split("-")[0].strip()

    if time_str.lower() == "noon":
        hour, minute = 12, 0
    elif time_str.lower() == "midnight":
        hour, minute = 0, 0
    else:
        time_str = time_str.lower().replace(".", "")
        match = re.match(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)", time_str)
        if not match:
            return None
        hour = int(match.group(1))
        minute = int(match.group(2) or 0)
        if match.group(3) == "pm" and hour != 12:
            hour += 12
        elif match.group(3) == "am" and hour == 12:
            hour = 0

    naive = datetime(event_date.year, event_date.month, event_date.day, hour, minute)
    return PACIFIC.localize(naive)


def parse_runtime_from_metadata(metadata_text):
    """Extract runtime in minutes from film metadata like '170 min.' or '95 min'."""
    match = re.search(r"(\d+)\s*min", metadata_text)
    if match:
        return int(match.group(1))
    return None


def lookup_runtime_tmdb(title):
    """Look up a film's runtime via TMDb API (powers cinelength.com)."""
    try:
        # Strip suffixes like "in 35mm", "in 4K" for better search results
        clean_title = re.sub(r"\s+in\s+(35mm|4K|DCP|70mm)\s*$", "", title, flags=re.IGNORECASE).strip()
        resp = requests.get(
            f"{TMDB_BASE_URL}/search/movie",
            params={"api_key": TMDB_API_KEY, "language": "en-US", "query": clean_title, "page": 1},
            timeout=10,
        )
        resp.raise_for_status()
        results = resp.json().get("results", [])
        if not results:
            return None
        movie_id = results[0]["id"]
        detail = requests.get(
            f"{TMDB_BASE_URL}/movie/{movie_id}",
            params={"api_key": TMDB_API_KEY, "language": "en-US"},
            timeout=10,
        )
        detail.raise_for_status()
        runtime = detail.json().get("runtime")
        if runtime and runtime > 0:
            return runtime
    except requests.RequestException:
        pass
    return None


def fetch_session_times(ticketure_id):
    """Fetch start/end times from the Ticketure sessions API."""
    try:
        resp = requests.get(
            f"{TICKETURE_API}/{ticketure_id}/sessions",
            timeout=10,
        )
        if resp.status_code != 200:
            return None, None
        data = resp.json()
        sessions = data.get("event_session", {}).get("_data", [])
        if not sessions:
            return None, None
        session = sessions[0]
        start = datetime.fromisoformat(session["start_datetime"].replace("Z", "+00:00"))
        end = datetime.fromisoformat(session["end_datetime"].replace("Z", "+00:00"))
        return start.astimezone(PACIFIC), end.astimezone(PACIFIC)
    except (requests.RequestException, KeyError, ValueError):
        return None, None


def filter_and_parse_events(events_dict):
    """Filter to Screenings/Conversations and parse into structured dicts."""
    parsed = []

    for event_id, event in events_dict.items():
        # Check programTypesCollection for included types
        program_types = set()
        ptc = event.get("programTypesCollection", {})
        if ptc and ptc.get("items"):
            for item in ptc["items"]:
                name = item.get("name", "")
                if name:
                    program_types.add(name)

        matching_types = program_types & INCLUDED_TYPES
        if not matching_types:
            continue

        # Extract basic fields
        title = extract_text_from_rich_text(event.get("programTitle") or event.get("title", {}))
        if not title:
            title = event.get("slug", event_id).replace("-", " ").title()

        # Get the HTML title if available for richer display
        title_html = ""
        title_field = event.get("title", {})
        if isinstance(title_field, dict):
            title_html = title_field.get("html", "")

        slug = event.get("slug", "")
        url = f"{EVENT_BASE_URL}{slug}" if slug else ""

        description = extract_text_from_rich_text(event.get("filmDescription1"))
        tagline = extract_text_from_rich_text(event.get("programTagline"))

        # Parse dates
        start_str = event.get("activeStartDate", "")
        end_str = event.get("activeEndDate", "")
        if not start_str:
            continue

        event_date = datetime.fromisoformat(start_str.replace("Z", "+00:00")).date()

        # Parse metadata for time and location
        metadata_text = extract_text_from_rich_text(event.get("filmMetadata1"))
        metadata = parse_metadata(metadata_text)

        location = metadata.get("location", "Academy Museum of Motion Pictures")
        time_str = metadata.get("time", "")
        cost = metadata.get("cost", "")

        # Get runtime: parse from metadata, fall back to TMDb
        runtime_min = parse_runtime_from_metadata(metadata_text)
        if runtime_min is None and "Screenings" in matching_types:
            runtime_min = lookup_runtime_tmdb(title)
            if runtime_min:
                print(f"  TMDb lookup: {title} → {runtime_min} min")

        # Get exact times from Ticketure sessions API
        ticketure_id = event.get("ticketureId") or event.get("ticketureIdProduction") or event_id
        tk_start, tk_end = fetch_session_times(ticketure_id)

        # Build datetime: prefer Ticketure, fall back to parsed metadata, then all-day
        all_day = False
        if tk_start and tk_end:
            dt_start = tk_start
            dt_end = tk_end
            time_str = dt_start.strftime("%-I:%M %p").replace(":00 ", " ").lower()
        elif time_str:
            dt_start = parse_time_string(time_str, event_date)
            if dt_start:
                if runtime_min:
                    duration = timedelta(minutes=runtime_min)
                elif "Screenings" in matching_types:
                    duration = timedelta(hours=2)
                else:
                    duration = timedelta(hours=1, minutes=30)
                dt_end = dt_start + duration
            else:
                all_day = True
                dt_start = event_date
                dt_end = event_date + timedelta(days=1)
        else:
            all_day = True
            dt_start = event_date
            dt_end = event_date + timedelta(days=1)

        # Image
        image_url = ""
        img = event.get("image")
        if img and isinstance(img, dict):
            image_url = img.get("url", "")

        # Extract film technical metadata for screenings
        film_info = ""
        if "Screenings" in matching_types and not metadata.get("location"):
            film_info = metadata_text

        parsed.append({
            "id": event_id,
            "title": title,
            "title_html": title_html,
            "url": url,
            "description": description,
            "tagline": tagline,
            "location": location,
            "dt_start": dt_start,
            "dt_end": dt_end,
            "all_day": all_day,
            "event_date": event_date,
            "time_str": time_str,
            "cost": cost,
            "film_info": film_info,
            "runtime_min": runtime_min,
            "categories": sorted(matching_types),
            "image_url": image_url,
            "members_only": event.get("membersOnly", False),
        })

    # Sort by start date/time
    # Sort by actual start time; all-day events sort to start of their date
    def sort_key(e):
        if e["all_day"]:
            return datetime(e["event_date"].year, e["event_date"].month, e["event_date"].day, tzinfo=PACIFIC)
        return e["dt_start"]

    parsed.sort(key=sort_key)
    return parsed


def scrape_all_events(today=None):
    """Scrape all events across the 3-month lookahead window."""
    ranges = get_date_ranges(today)
    all_events = {}

    for start, end in ranges:
        html = fetch_calendar_page(start, end)
        events = extract_events_json(html)
        # Merge, deduplicating by event ID
        for eid, event in events.items():
            if eid not in all_events:
                all_events[eid] = event

    return filter_and_parse_events(all_events)
