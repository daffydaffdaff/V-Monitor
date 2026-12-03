#!/usr/bin/env python3
"""Vinted-Monitor für "fliggsy" – Push (ntfy.sh) + E-Mail (SMTP).

Konfiguration über Umgebungsvariablen (siehe unten). Modi:
  - Einmal-Lauf (Standard, z. B. für GitHub Actions / cron)
  - Dauerlauf:  LOOP=1 python vinted_monitor.py  (z. B. Raspberry Pi / VPS)
"""
import json
import os
import random
import re
import smtplib
import sys
import time
from email.message import EmailMessage
from pathlib import Path

import requests

# ---------- Konfiguration ----------
DOMAIN = os.getenv("VINTED_DOMAIN", "www.vinted.de")
QUERIES = [q.strip() for q in os.getenv(
    "QUERIES", "fliggsy,fliggsy hoodie,fliggsy shirt,fliggsy for the people").split(",") if q.strip()]
KA_MUST = os.getenv("KA_MUST_CONTAIN", "fliggsy").lower()  # Kleinanzeigen: Filter gegen Fehltreffer
MUST_CONTAIN = os.getenv("MUST_CONTAIN", "").lower()  # optionaler Filter auf den Titel
SEEN_FILE = Path(os.getenv("SEEN_FILE", "seen.json"))
INTERVAL = int(os.getenv("INTERVAL_SECONDS", "240"))  # nur im LOOP-Modus

NTFY_TOPIC = os.getenv("NTFY_TOPIC", "")  # z. B. "fliggsy-alarm-8f3k29"
NTFY_SERVER = os.getenv("NTFY_SERVER", "https://ntfy.sh")

SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "465"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASS = os.getenv("SMTP_PASS", "")  # Gmail: App-Passwort!
MAIL_TO = os.getenv("MAIL_TO", SMTP_USER)

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
}


# ---------- Vinted ----------
def new_session() -> requests.Session:
    """Session mit Cookies von der Startseite (Vinted verlangt einen Session-Cookie)."""
    s = requests.Session()
    s.headers.update(HEADERS)
    r = s.get(f"https://{DOMAIN}/", timeout=20)
    r.raise_for_status()
    return s


ITEM_RE = re.compile(r"items\\?/(\d{6,})-([\w%\-]+)")


def search(session: requests.Session, query: str) -> list[dict]:
    """Vinted hat /api/v2/catalog/items abgeschaltet -> wir lesen die
    normale /catalog-Seite und ziehen Artikel-IDs + Titel (aus dem URL-Slug) heraus."""
    r = session.get(
        f"https://{DOMAIN}/catalog",
        params={"search_text": query, "order": "newest_first"},
        headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
        timeout=20,
    )
    if r.status_code in (401, 403, 429):
        raise PermissionError(f"HTTP {r.status_code}")
    r.raise_for_status()

    items: dict[int, dict] = {}
    for m in ITEM_RE.finditer(r.text):
        item_id = int(m.group(1))
        if item_id in items:
            continue
        slug = m.group(2)
        items[item_id] = {
            "id": item_id,
            "title": slug.replace("-", " "),
            "url": f"https://{DOMAIN}/items/{item_id}-{slug}",
        }
        if len(items) >= 40:
            break

    if not items:  # Diagnose, damit man sieht, WARUM nichts gefunden wurde
        html = r.text
        t = re.search(r"<title>(.*?)</title>", html, re.S)
        print(f"[DIAGNOSE] '{query}': HTTP {r.status_code}, {len(html)} Zeichen, "
              f"Titel: {t.group(1).strip()[:80] if t else '-'}, "
              f"'/items/' kommt {html.count('/items/')}x vor, "
              f"Hinweis auf Captcha/Block: "
              f"{any(w in html.lower() for w in ('captcha', 'datadome', 'cloudflare', 'access denied'))}",
              file=sys.stderr)
    return list(items.values())


KA_RE = re.compile(r"/s-anzeige/([\w%\-]+)/(\d{6,})-\d+-\d+")


def search_kleinanzeigen(session: requests.Session, query: str) -> list[dict]:
    """Kleinanzeigen-Suche: https://www.kleinanzeigen.de/s-<suchbegriff-mit-bindestrichen>/k0"""
    slug = re.sub(r"[^\w]+", "-", query.lower()).strip("-")
    r = session.get(
        f"https://www.kleinanzeigen.de/s-{slug}/k0",
        headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
        timeout=20,
    )
    if r.status_code in (401, 403, 429):
        raise PermissionError(f"HTTP {r.status_code}")
    r.raise_for_status()

    items: dict[int, dict] = {}
    for m in KA_RE.finditer(r.text):
        ad_slug, ad_id = m.group(1), int(m.group(2))
        # Kleinanzeigen zeigt bei wenigen Treffern auch "ähnliche" Anzeigen -> filtern
        if KA_MUST and KA_MUST not in ad_slug.lower():
            continue
        key = -ad_id  # negativ, damit IDs nie mit Vinted-IDs kollidieren
        if key not in items:
            items[key] = {
                "id": key,
                "title": ad_slug.replace("-", " "),
                "url": f"https://www.kleinanzeigen.de{m.group(0)}",
                "source": "Kleinanzeigen",
            }
    return list(items.values())


def search_all(session: requests.Session, query: str) -> list[dict]:
    items = search(session, query)
    for it in items:
        it["source"] = "Vinted"
    try:
        items += search_kleinanzeigen(session, query)
    except (PermissionError, requests.RequestException) as e:
        # Ein Ausfall bei Kleinanzeigen darf die Vinted-Suche nicht kippen
        print(f"[WARNUNG] Kleinanzeigen '{query}': {e}", file=sys.stderr)
    return items


def price_of(item: dict) -> str:
    p = item.get("price")
    if not p:
        return "siehe Link"
    if isinstance(p, dict):
        return f"{p.get('amount')} {p.get('currency_code', '')}".strip()
    return f"{p} {item.get('currency', '')}".strip()


# ---------- Benachrichtigungen ----------
def notify(item: dict) -> None:
    title = item.get("title", "?")
    url = item.get("url") or f"https://{DOMAIN}/items/{item['id']}"
    body = f"{title}\nPreis: {price_of(item)}\nGröße: {item.get('size_title', '?')}\n{url}"

    if NTFY_TOPIC:
        try:
            requests.post(
                f"{NTFY_SERVER}/{NTFY_TOPIC}",
                data=body.encode("utf-8"),
                headers={
                    "Title": f"FLIGGSY auf {item.get('source', 'Vinted')}!".encode("utf-8"),
                    "Priority": "urgent",
                    "Tags": "rotating_light,shirt",
                    "Click": url,
                },
                timeout=15,
            )
        except requests.RequestException as e:
            print(f"ntfy-Fehler: {e}", file=sys.stderr)

    if SMTP_USER and SMTP_PASS:
        try:
            msg = EmailMessage()
            msg["Subject"] = f"🚨 Fliggsy auf {item.get('source', 'Vinted')}: {title}"
            msg["From"] = SMTP_USER
            msg["To"] = MAIL_TO
            msg.set_content(body)
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=20) as smtp:
                smtp.login(SMTP_USER, SMTP_PASS)
                smtp.send_message(msg)
        except Exception as e:  # noqa: BLE001
            print(f"Mail-Fehler: {e}", file=sys.stderr)

    print(f"[NEU] {title} | {price_of(item)} | {url}")


# ---------- Hauptlogik ----------
def load_seen() -> tuple[set[int], bool]:
    if SEEN_FILE.exists():
        return set(json.loads(SEEN_FILE.read_text())), False
    return set(), True  # erster Lauf


def save_seen(seen: set[int]) -> None:
    SEEN_FILE.write_text(json.dumps(sorted(seen)[-5000:]))


def run_once(session: requests.Session) -> None:
    seen, first_run = load_seen()
    found: dict[int, dict] = {}
    for q in QUERIES:
        for item in search_all(session, q):
            text = f"{item.get('title', '')} {item.get('description', '')} " \
                   f"{(item.get('brand_title') or '')}".lower()
            if MUST_CONTAIN in text:
                found[item["id"]] = item
        time.sleep(random.uniform(2, 5))  # kleine Pause zwischen Suchen

    new_items = [it for i, it in found.items() if i not in seen]
    if first_run:
        print(f"Erster Lauf: {len(found)} bestehende Treffer gespeichert (keine Benachrichtigung).")
        for it in found.values():
            print(f"  - {it.get('title')} | {price_of(it)} | {it.get('url')}")
    else:
        for it in new_items:
            notify(it)
    save_seen(seen | set(found))


def main() -> None:
    if not NTFY_TOPIC and not (SMTP_USER and SMTP_PASS):
        sys.exit("Bitte NTFY_TOPIC und/oder SMTP_USER + SMTP_PASS setzen.")

    session = new_session()
    if os.getenv("LOOP") != "1":
        run_once(session)
        return

    backoff = 0
    while True:
        try:
            run_once(session)
            backoff = 0
        except PermissionError as e:
            backoff = min(max(backoff * 2, 300), 3600)  # 5 → 10 → … max. 60 min
            print(f"Blockiert ({e}) – neue Session, Pause {backoff}s", file=sys.stderr)
            time.sleep(backoff)
            try:
                session = new_session()
            except requests.RequestException:
                pass
            continue
        except requests.RequestException as e:
            print(f"Netzwerkfehler: {e}", file=sys.stderr)
        time.sleep(INTERVAL + random.uniform(-30, 30))


if __name__ == "__main__":
    main()
