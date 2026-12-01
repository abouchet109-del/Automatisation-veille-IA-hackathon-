from __future__ import annotations

import json
import re
import sys
from datetime import datetime
from pathlib import Path

import httpx

from hackwatch.models import Hackathon

# Flux public de la page https://luma.com/paris (même appel que le site, sans connexion).
FEED = "https://api.lu.ma/discover/get-paginated-events"
DETAIL = "https://api.lu.ma/event/get"
PARIS = "discplace-NdLrh1xJfeotJZC"
# Catégorie « AI » de https://luma.com/ai, centrée sur Paris : sans coordonnées, Luma localise par
# l'IP de l'appelant (les serveurs GitHub sont aux États-Unis).
AI_CATEGORY = {"discover_category_api_id": "cat-ai", "latitude": 48.8566, "longitude": 2.3522}
HEADERS = {"User-Agent": "hackwatch/0.1 (veille perso de hackathons ; usage non commercial)"}
# Hackathons, formats « -thon », et concours de recherche (ex. « Largest Post-Training Competition Ever »).
KEYWORDS = re.compile(
    r"\b(hack|generathon|buildathon|datathon|ideathon|game[ -]?jam|competition|compétition|concours"
    r"|post-training|fine-tun|rlhf|leaderboard)", re.I)
MAX_DETAILS = 30  # une requête de plus par candidat (titre ou calendrier correspondant), plafonné
MAX_PAGES = 4


def _text(node) -> str:
    """Texte brut d'une description ProseMirror."""
    if isinstance(node, dict):
        if "text" in node:
            return node["text"]
        return " ".join(filter(None, (_text(c) for c in node.get("content", []))))
    if isinstance(node, list):
        return " ".join(filter(None, (_text(c) for c in node)))
    return ""


def _dt(raw: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).replace(tzinfo=None) if raw else None
    except ValueError:
        return None


def _is_candidate(entry: dict) -> bool:
    name = entry["event"].get("name", "")
    return bool(KEYWORDS.search(name) or KEYWORDS.search((entry.get("calendar") or {}).get("name", "")))


def candidates(feed: dict) -> list[str]:
    return [e["event"]["api_id"] for e in feed.get("entries", []) if _is_candidate(e)]


def parse(feed: dict, details: dict[str, dict] | None = None) -> list[Hackathon]:
    """feed = réponse du flux Paris ; details = {api_id: réponse de /event/get} (optionnel)."""
    details = details or {}
    out = []
    for e in feed.get("entries", []):
        ev = e["event"]
        desc = _text((details.get(ev["api_id"]) or {}).get("description_mirror"))
        if not (_is_candidate(e) or KEYWORDS.search(desc)):
            continue
        geo = ev.get("geo_address_info") or {}
        online = ev.get("location_type") == "online"
        # Lieu : adresse complète pour que le filtre reconnaisse Paris / Île-de-France.
        loc = "Online" if online else (
            geo.get("full_address") or geo.get("city_state") or geo.get("address") or "")
        out.append(
            Hackathon(
                title=ev["name"],
                url=f"https://luma.com/{ev['url']}",
                source="luma",
                start=_dt(ev.get("start_at")),
                end=_dt(ev.get("end_at")),
                location=loc,
                is_online=online,
                description=" ".join(desc.split())[:1500] or (e.get("calendar") or {}).get("name", ""),
                registration_open=e.get("registration_availability") in ("open", "waitlist"),
            )
        )
    return out


_NEXT = re.compile(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S)
PROFILE = Path(__file__).resolve().parents[3] / "profile.json"


def calendar_feed(page: str) -> dict:
    """Événements à venir d'une page de calendrier public (https://luma.com/<slug>), au même format
    que le flux Paris : {"entries": [...]}."""
    m = _NEXT.search(page)
    if not m:
        raise ValueError("__NEXT_DATA__ introuvable sur la page du calendrier Luma")
    data = json.loads(m.group(1))["props"]["pageProps"]["initialData"]["data"]
    return {"entries": (data.get("upcoming") or {}).get("entries", [])}


def merge(feeds: list[dict]) -> dict:
    """Fusionne plusieurs flux sans doublon d'événement (même api_id)."""
    seen: set[str] = set()
    entries = []
    for feed in feeds:
        for e in feed.get("entries", []):
            if e["event"]["api_id"] not in seen:
                seen.add(e["event"]["api_id"])
                entries.append(e)
    return {"entries": entries}


def calendar_urls(path: Path = PROFILE) -> list[str]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))["sources"].get("luma_calendriers", [])
    except (OSError, ValueError, KeyError):
        return []


def discover(client: httpx.Client, params: dict, max_pages: int = MAX_PAGES) -> dict:
    """Flux de découverte Luma, page par page (curseur next_cursor), plafonné à max_pages."""
    entries, cursor = [], None
    for _ in range(max_pages):
        r = client.get(FEED, params={**params, "pagination_limit": 50,
                                     **({"pagination_cursor": cursor} if cursor else {})})
        r.raise_for_status()
        page = r.json()
        entries += page.get("entries", [])
        cursor = page.get("next_cursor")
        if not (cursor and page.get("has_more", True)):
            break
    return {"entries": entries}


def fetch(client: httpx.Client | None = None) -> list[Hackathon]:
    client = client or httpx.Client(headers=HEADERS, timeout=30)
    feeds = [discover(client, {"discover_place_api_id": PARIS})]
    try:
        feeds.append(discover(client, AI_CATEGORY))
    except Exception as e:  # la catégorie IA complète le flux Paris, elle ne doit pas le bloquer
        print(f"[warn] flux Luma IA en échec : {e}", file=sys.stderr)
    for url in calendar_urls():  # une page par calendrier ; un calendrier en échec ne bloque pas les autres
        try:
            page = client.get(url, follow_redirects=True)
            page.raise_for_status()
            feeds.append(calendar_feed(page.text))
        except Exception as e:
            print(f"[warn] calendrier Luma {url} en échec : {e}", file=sys.stderr)
    feed = merge(feeds)
    details = {}
    for api_id in candidates(feed)[:MAX_DETAILS]:
        d = client.get(DETAIL, params={"event_api_id": api_id})
        if d.status_code == 200:
            details[api_id] = d.json()
    return parse(feed, details)
