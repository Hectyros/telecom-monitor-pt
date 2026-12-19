import json
import math
import os
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

CF_API_TOKEN = os.environ.get("CF_API_TOKEN", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
OUTAGES_FILE = "outages.json"
HISTORY_FILE = "history.json"

# v2: timestamps das notícias passam a ser a data de publicação (pubDate),
# eventos deduplicados por incidente e falhas do Radar persistidas no histórico.
HISTORY_SCHEMA_VERSION = 2

OPERATORS = {
    "MEO": 3243,
    "NOS": 2860,
    "Vodafone": 12353,
    "DIGI": 210118,
}
VALID_OPERATORS = {"NOS", "MEO", "Vodafone", "DIGI", "Desconhecido"}
VALID_TIPOS = {"FIXA", "MOVEL", "AMBAS", "DESCONHECIDO"}

NEWS_QUERIES = [
    '("NOS" OR "MEO" OR "Vodafone" OR "DIGI") ("sem internet" OR "falha" OR "avaria" OR "corte fibra") Portugal',
    '("sem rede" OR "sem serviço") ("NOS" OR "MEO" OR "Vodafone" OR "DIGI") Portugal',
]

# Modelos Gemini preferidos, por ordem. Se nenhum estiver disponível para a chave,
# escolhe-se um "flash" estável (sem preview/tts/imagem/áudio).
PREFERRED_GEMINI_MODELS = [
    "models/gemini-2.5-flash-lite",
    "models/gemini-2.5-flash",
    "models/gemini-flash-lite-latest",
    "models/gemini-flash-latest",
]

# Janela para considerar duas notícias como o mesmo incidente.
NEWS_DEDUP_WINDOW = timedelta(hours=48)
# Uma sonda RIPE só gera um evento por este intervalo (evita routers que desligam todas as noites).
RIPE_EVENT_COOLDOWN = timedelta(hours=24)
# Distância para considerar duas sondas do mesmo operador como falha correlacionada.
RIPE_CORRELATION_KM = 30.0


def load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def parse_iso(ts):
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def parse_rfc822(value):
    try:
        dt = parsedate_to_datetime(value)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def norm_zone(value):
    import unicodedata
    s = str(value or "").strip().upper()
    s = "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")
    return s


def haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def safe_https(link):
    link = str(link or "").strip()
    return link if link.startswith("https://") else None


# ---------------------------------------------------------------- Cloudflare

def fetch_cloudflare_operator(op_name, asn):
    params = urllib.parse.urlencode({
        "asn": asn,
        "location": "PT",
        "dateRange": "7d",
        "limit": 20,
        "format": "json",
    })
    url = f"https://api.cloudflare.com/client/v4/radar/annotations/outages?{params}"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {CF_API_TOKEN}",
            "User-Agent": "telecom-monitor-pt/1.0",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    outages = []
    for item in data.get("result", {}).get("annotations", []):
        outage_info = item.get("outage", {})
        end_date = item.get("endDate")
        outages.append({
            "operator": op_name,
            "asn": asn,
            "date_start": item.get("startDate"),
            "date_end": end_date,
            "scope": outage_info.get("outageCause") or outage_info.get("outageType") or "desconhecido",
            "description": item.get("description") or f"Anomalia detetada em {op_name} (AS{asn})",
            "severity": "alta" if not end_date else "media",
            "source": "cloudflare_radar",
        })
    return outages


# ---------------------------------------------------------------- RIPE Atlas

def fetch_ripe_probes(op_name, asn):
    url = f"https://atlas.ripe.net/api/v2/probes/?country_code=PT&asn_v4={asn}&page_size=200"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "telecom-monitor-pt/1.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    probes = []
    for p in data.get("results", []):
        status_info = p.get("status", {})
        status_name = status_info.get("name", "Unknown")
        if status_name in ("Abandoned", "Written Off"):
            continue
        geom = p.get("geometry") or {}
        coords = geom.get("coordinates") or [None, None]
        probes.append({
            "id": p.get("id"),
            "operator": op_name,
            "asn": asn,
            "status": status_name,
            "since": status_info.get("since"),
            "lat": coords[1],
            "lon": coords[0],
        })
    return probes


# ---------------------------------------------------------------- Notícias

def fetch_google_news_rss():
    items = []
    seen_links = set()
    for q in NEWS_QUERIES:
        params = urllib.parse.urlencode({"q": q, "hl": "pt-PT", "gl": "PT", "ceid": "PT:pt-150"})
        url = f"https://news.google.com/rss/search?{params}"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            xml_data = resp.read()
        root = ET.fromstring(xml_data)
        for item in root.findall("./channel/item")[:15]:
            title = (item.findtext("title") or "").strip()
            link = safe_https(item.findtext("link"))
            pub_date = (item.findtext("pubDate") or "").strip()
            if not link or link in seen_links:
                continue
            seen_links.add(link)
            pub_dt = parse_rfc822(pub_date)
            items.append({
                "title": title,
                "link": link,
                "pubDate": pub_dt.isoformat() if pub_dt else None,
            })
    return items


def gemini_request(url, body=None):
    headers = {"Accept": "application/json", "x-goog-api-key": GEMINI_API_KEY}
    data = None
    method = "GET"
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
        method = "POST"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get_available_gemini_model():
    data = gemini_request("https://generativelanguage.googleapis.com/v1beta/models?pageSize=200")
    available = [
        m.get("name", "")
        for m in data.get("models", [])
        if "generateContent" in m.get("supportedGenerationMethods", [])
    ]
    for preferred in PREFERRED_GEMINI_MODELS:
        if preferred in available:
            return preferred

    banned = ("preview", "exp", "tts", "image", "audio", "live", "thinking")
    stable = [c for c in available if not any(b in c.lower() for b in banned)]
    for kind in ("flash-lite", "flash"):
        matches = sorted((c for c in stable if kind in c.lower()), reverse=True)
        if matches:
            return matches[0]
    if stable:
        return stable[0]
    raise RuntimeError("Nenhum modelo Gemini com generateContent disponível para esta API Key.")


def analyze_news_with_gemini(news_items):
    """Devolve uma lista de incidentes validados, cada um ligado a uma notícia pelo índice."""
    if not GEMINI_API_KEY or not news_items:
        return []

    model_name = get_available_gemini_model()
    indexed = [
        {"id": i, "title": n["title"], "pubDate": n["pubDate"]}
        for i, n in enumerate(news_items)
    ]

    prompt = (
        "És um analista de redes de telecomunicações em Portugal. "
        "Analisa a lista de notícias abaixo e identifica APENAS falhas/avarias/quebras REAIS de "
        "internet fixa, fibra, televisão ou rede móvel em Portugal (NOS, MEO, Vodafone ou DIGI).\n"
        "IGNORA: negócios, preços, resultados financeiros, promoções, outros países, "
        "notícias sobre compensações/créditos/indemnizações a clientes, multas, "
        "e artigos de opinião ou balanço que não descrevam uma falha concreta.\n"
        "Uma falha prolongada que AINDA afeta clientes conta como incidente.\n"
        "Cada notícia tem um 'id' e uma 'pubDate'. Se várias notícias descrevem o mesmo incidente, "
        "devolve-o UMA só vez, com todos os ids em 'source_ids'.\n\n"
        "Devolve APENAS um array JSON válido (sem markdown), onde cada objeto tem:\n"
        '- "operator": "NOS" | "MEO" | "Vodafone" | "DIGI" | "Desconhecido"\n'
        '- "distrito": string em MAIÚSCULAS ou null\n'
        '- "concelho": string em MAIÚSCULAS ou null\n'
        '- "freguesia": string em MAIÚSCULAS ou null\n'
        '- "tipo": "FIXA" | "MOVEL" | "AMBAS" | "DESCONHECIDO"\n'
        '- "resumo": frase curta em português de Portugal\n'
        '- "source_ids": array de inteiros (ids das notícias)\n\n'
        "Se não houver nenhuma falha real, devolve [].\n\n"
        "Notícias:\n" + json.dumps(indexed, ensure_ascii=False)
    )

    url = f"https://generativelanguage.googleapis.com/v1beta/{model_name}:generateContent"
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
    }
    try:
        resp_data = gemini_request(url, body)
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Modelo {model_name} devolveu HTTP {e.code}: {err_body[:300]}")

    text = resp_data["candidates"][0]["content"]["parts"][0]["text"]
    parsed = json.loads(text)
    if not isinstance(parsed, list):
        return []

    incidents = []
    for ev in parsed:
        if not isinstance(ev, dict):
            continue
        ids = [i for i in (ev.get("source_ids") or []) if isinstance(i, int) and 0 <= i < len(news_items)]
        if not ids:
            continue
        sources = [news_items[i] for i in ids]
        dates = [parse_iso(s["pubDate"]) for s in sources if s.get("pubDate")]
        dates = [d for d in dates if d]
        operator = ev.get("operator") if ev.get("operator") in VALID_OPERATORS else "Desconhecido"
        tipo = ev.get("tipo") if ev.get("tipo") in VALID_TIPOS else "DESCONHECIDO"
        incidents.append({
            "operator": operator,
            "distrito": (str(ev["distrito"]).strip().upper() or None) if ev.get("distrito") else None,
            "concelho": (str(ev["concelho"]).strip().upper() or None) if ev.get("concelho") else None,
            "freguesia": (str(ev["freguesia"]).strip().upper() or None) if ev.get("freguesia") else None,
            "tipo": tipo,
            "resumo": str(ev.get("resumo") or "").strip()[:300],
            "links": [s["link"] for s in sources],
            "published_at": min(dates).isoformat() if dates else None,
        })
    return incidents


def zone_key(ev):
    return norm_zone(ev.get("concelho")) or norm_zone(ev.get("distrito")) or "NACIONAL"


def merge_news_incident(events, inc, detected_at):
    """Junta o incidente a um evento existente (mesmo operador, zona e janela de 48h) ou cria um novo."""
    ts = parse_iso(inc["published_at"]) or parse_iso(detected_at)
    key = (inc["operator"], zone_key(inc))
    for ev in reversed(events):
        if ev.get("source") != "google_news_gemini":
            continue
        if (ev.get("operator"), zone_key(ev)) != key:
            continue
        ev_ts = parse_iso(ev.get("timestamp"))
        if ev_ts and abs(ev_ts - ts) <= NEWS_DEDUP_WINDOW:
            links = ev.setdefault("links", [ev["link"]] if ev.get("link") else [])
            for link in inc["links"]:
                if link not in links:
                    links.append(link)
            ev["reports"] = len(links)
            if ts < ev_ts:
                ev["timestamp"] = ts.isoformat()
            if not ev.get("freguesia") and inc.get("freguesia"):
                ev["freguesia"] = inc["freguesia"]
            return False

    events.append({
        "id": f"news:{inc['links'][0]}",
        "timestamp": ts.isoformat(),
        "detected_at": detected_at,
        "source": "google_news_gemini",
        "operator": inc["operator"],
        "distrito": inc["distrito"],
        "concelho": inc["concelho"],
        "freguesia": inc["freguesia"],
        "tipo": inc["tipo"],
        "description": inc["resumo"] or "Relato de falha detetado em notícias",
        "link": inc["links"][0],
        "links": inc["links"],
        "reports": len(inc["links"]),
    })
    return True


# ---------------------------------------------------------------- Histórico

def migrate_history(history):
    if history.get("schema_version", 1) >= HISTORY_SCHEMA_VERSION:
        return history
    # Os eventos de notícias da v1 tinham a data da recolha em vez da data da notícia
    # e não eram deduplicados: descartam-se e as notícias voltam a ser analisadas.
    history["events"] = [e for e in history.get("events", []) if e.get("source") != "google_news_gemini"]
    history["seen_news_links"] = []
    history["schema_version"] = HISTORY_SCHEMA_VERSION
    return history


def upsert_radar_events(events, outages, now):
    by_id = {e.get("id"): e for e in events if e.get("source") == "cloudflare_radar"}
    for o in outages:
        if not o.get("date_start"):
            continue
        eid = f"cf:{o['asn']}:{o['date_start']}"
        if eid in by_id:
            by_id[eid]["date_end"] = o.get("date_end")
            continue
        ev = {
            "id": eid,
            "timestamp": o["date_start"],
            "detected_at": now,
            "date_end": o.get("date_end"),
            "source": "cloudflare_radar",
            "operator": o["operator"],
            "asn": o["asn"],
            "distrito": None,
            "concelho": None,
            "freguesia": None,
            "tipo": "DESCONHECIDO",
            "scope": o.get("scope"),
            "description": f"Cloudflare Radar: {o.get('description')}",
        }
        events.append(ev)
        by_id[eid] = ev


def add_ripe_events(events, probes, prev_states, now):
    now_dt = parse_iso(now)
    last_event = {}
    for e in events:
        if e.get("source") == "ripe_atlas":
            ts = parse_iso(e.get("timestamp"))
            if ts:
                last_event[e.get("probe_id")] = max(ts, last_event.get(e.get("probe_id"), ts))

    went_down = [
        p for p in probes
        if prev_states.get(str(p["id"])) == "Connected" and p["status"] == "Disconnected"
    ]
    for p in went_down:
        last = last_event.get(p["id"])
        if last and now_dt - last < RIPE_EVENT_COOLDOWN:
            continue
        neighbours = [
            q["id"] for q in went_down
            if q["id"] != p["id"] and q["operator"] == p["operator"]
            and None not in (p["lat"], p["lon"], q["lat"], q["lon"])
            and haversine_km(p["lat"], p["lon"], q["lat"], q["lon"]) <= RIPE_CORRELATION_KM
        ]
        correlated = bool(neighbours)
        events.append({
            "id": f"ripe:{p['id']}:{now}",
            "timestamp": now,
            "source": "ripe_atlas",
            "probe_id": p["id"],
            "operator": p["operator"],
            "asn": p["asn"],
            "distrito": None,
            "concelho": None,
            "freguesia": None,
            "tipo": "DESCONHECIDO",
            "lat": p["lat"],
            "lon": p["lon"],
            "correlated": correlated,
            "description": (
                f"Sonda RIPE #{p['id']} ({p['operator']}) ficou offline"
                + (f" em simultâneo com {len(neighbours)} sonda(s) próxima(s) — possível falha regional" if correlated else "")
            ),
        })


def main():
    now = datetime.now(timezone.utc).isoformat()
    all_outages = []
    all_probes = []
    errors = []

    # 1. Cloudflare Radar
    if not CF_API_TOKEN:
        errors.append("CF_API_TOKEN não configurado nos Secrets.")
    else:
        for op_name, asn in OPERATORS.items():
            try:
                all_outages.extend(fetch_cloudflare_operator(op_name, asn))
            except Exception as e:
                errors.append(f"Cloudflare {op_name} (AS{asn}): {e}")

    # 2. RIPE Atlas
    for op_name, asn in OPERATORS.items():
        try:
            all_probes.extend(fetch_ripe_probes(op_name, asn))
        except Exception as e:
            errors.append(f"RIPE Atlas {op_name} (AS{asn}): {e}")

    # 3. Histórico persistente
    history = migrate_history(load_json(
        HISTORY_FILE,
        {"schema_version": HISTORY_SCHEMA_VERSION, "events": [], "probe_states": {}, "seen_news_links": []},
    ))
    prev_states = history.get("probe_states", {})
    events = history.get("events", [])
    seen_news = list(dict.fromkeys(history.get("seen_news_links", [])))  # mantém a ordem de inserção

    upsert_radar_events(events, all_outages, now)
    add_ripe_events(events, all_probes, prev_states, now)
    new_states = dict(prev_states)
    for p in all_probes:
        new_states[str(p["id"])] = p["status"]

    # 4. Notícias (Google News RSS) + Gemini IA
    if not GEMINI_API_KEY:
        errors.append("GEMINI_API_KEY não configurado nos Secrets.")
    else:
        try:
            seen_set = set(seen_news)
            unseen = [n for n in fetch_google_news_rss() if n["link"] not in seen_set]
            if unseen:
                incidents = analyze_news_with_gemini(unseen)
                # Só se altera o histórico depois de a análise terminar sem erros.
                for inc in incidents:
                    merge_news_incident(events, inc, now)
                seen_news.extend(n["link"] for n in unseen)
        except Exception as e:
            errors.append(f"News/Gemini: {e}")

    all_outages.sort(key=lambda x: x.get("date_start") or "", reverse=True)
    events.sort(key=lambda e: e.get("timestamp") or "")
    events = events[-2000:]
    seen_news = seen_news[-1000:]

    with open(OUTAGES_FILE, "w", encoding="utf-8") as f:
        json.dump(
            {
                "updated_at": now,
                "outages": all_outages,
                "ripe_summary": {
                    "total_probes": len(all_probes),
                    "connected": sum(1 for p in all_probes if p["status"] == "Connected"),
                    "disconnected": sum(1 for p in all_probes if p["status"] == "Disconnected"),
                },
                "ripe_probes": all_probes,
                "errors": errors,
            },
            f,
            ensure_ascii=False,
            indent=2,
        )

    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(
            {
                "schema_version": HISTORY_SCHEMA_VERSION,
                "updated_at": now,
                "events": events,
                "probe_states": new_states,
                "seen_news_links": seen_news,
            },
            f,
            ensure_ascii=False,
            indent=2,
        )


if __name__ == "__main__":
    main()
