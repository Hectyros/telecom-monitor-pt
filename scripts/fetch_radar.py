import json
import os
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

CF_API_TOKEN = os.environ.get("CF_API_TOKEN", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
OUTAGES_FILE = "outages.json"
HISTORY_FILE = "history.json"

OPERATORS = {
    "MEO": 3243,
    "NOS": 2860,
    "Vodafone": 12353,
    "DIGI": 210118,
}

NEWS_QUERIES = [
    '("NOS" OR "MEO" OR "Vodafone" OR "DIGI") ("sem internet" OR "falha" OR "avaria" OR "corte fibra") Portugal',
    '("sem rede" OR "sem serviço") ("NOS" OR "MEO" OR "Vodafone" OR "DIGI") Portugal',
]


def load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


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
        geom = p.get("geometry", {})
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
            link = (item.findtext("link") or "").strip()
            pub_date = (item.findtext("pubDate") or "").strip()
            if not link or link in seen_links:
                continue
            seen_links.add(link)
            items.append({"title": title, "link": link, "pubDate": pub_date})
    return items


def get_available_gemini_model():
    """Pergunta à API do Gemini qual o melhor modelo disponível para generateContent."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models?key={GEMINI_API_KEY}"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    candidates = []
    for m in data.get("models", []):
        methods = m.get("supportedGenerationMethods", [])
        if "generateContent" in methods:
            name = m.get("name", "")  # ex: "models/gemini-2.5-flash"
            candidates.append(name)

    # Preferência por modelos flash rápidos e gratuitos
    for preferred in ("flash-lite", "flash"):
        for c in candidates:
            if preferred in c.lower() and "image" not in c.lower() and "audio" not in c.lower():
                return c

    if candidates:
        return candidates[0]
    raise RuntimeError("Nenhum modelo Gemini com generateContent disponível para esta API Key.")


def analyze_news_with_gemini(news_items):
    if not GEMINI_API_KEY or not news_items:
        return []

    model_name = get_available_gemini_model()

    prompt = (
        "És um analista de redes de telecomunicações em Portugal. "
        "Analisa a lista de notícias abaixo e identifica APENAS incidentes reais de falha/quebra/avaria "
        "de internet fixa, fibra ou rede móvel em Portugal (NOS, MEO, Vodafone ou DIGI). "
        "Ignora notícias de negócios, preços, resultados financeiros, promoções ou outros países.\n\n"
        "Devolve APENAS um array JSON válido (sem markdown), onde cada objeto tem:\n"
        '- "operator": "NOS" | "MEO" | "Vodafone" | "DIGI" | "Desconhecido"\n'
        '- "distrito": string em MAIÚSCULAS ou null\n'
        '- "concelho": string em MAIÚSCULAS ou null\n'
        '- "freguesia": string em MAIÚSCULAS ou null\n'
        '- "tipo": "FIXA" | "MOVEL" | "AMBAS" | "DESCONHECIDO"\n'
        '- "resumo": frase curta em português de Portugal\n'
        '- "source_link": link exato da notícia\n\n'
        "Se não houver nenhuma falha real, devolve [].\n\n"
        "Notícias:\n" + json.dumps(news_items, ensure_ascii=False)
    )

    url = f"https://generativelanguage.googleapis.com/v1beta/{model_name}:generateContent?key={GEMINI_API_KEY}"
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp_data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Modelo {model_name} devolveu HTTP {e.code}: {err_body[:300]}")

    text = resp_data["candidates"][0]["content"]["parts"][0]["text"]
    parsed = json.loads(text)
    return parsed if isinstance(parsed, list) else []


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
    history = load_json(HISTORY_FILE, {"events": [], "probe_states": {}, "seen_news_links": []})
    prev_states = history.get("probe_states", {})
    events = history.get("events", [])
    seen_news = set(history.get("seen_news_links", []))
    new_states = dict(prev_states)

    for p in all_probes:
        pid = str(p["id"])
        curr_status = p["status"]
        if prev_states.get(pid) == "Connected" and curr_status == "Disconnected":
            events.append({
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
                "description": f"Sonda RIPE #{p['id']} ({p['operator']}) ficou offline",
            })
        new_states[pid] = curr_status

    # 4. Notícias (Google News RSS) + Gemini IA
    if not GEMINI_API_KEY:
        errors.append("GEMINI_API_KEY não configurado nos Secrets.")
    else:
        try:
            news_items = fetch_google_news_rss()
            unseen = [n for n in news_items if n["link"] not in seen_news]
            if unseen:
                extracted = analyze_news_with_gemini(unseen)
                for ev in extracted:
                    events.append({
                        "timestamp": now,
                        "source": "google_news_gemini",
                        "operator": ev.get("operator", "Desconhecido"),
                        "distrito": ev.get("distrito"),
                        "concelho": ev.get("concelho"),
                        "freguesia": ev.get("freguesia"),
                        "tipo": ev.get("tipo", "DESCONHECIDO"),
                        "description": ev.get("resumo") or "Relato de falha detetado em notícias",
                        "link": ev.get("source_link"),
                    })
                for n in unseen:
                    seen_news.add(n["link"])
        except Exception as e:
            errors.append(f"News/Gemini: {e}")

    all_outages.sort(key=lambda x: x.get("date_start") or "", reverse=True)
    events = events[-2000:]
    seen_news_list = list(seen_news)[-1000:]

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
                "updated_at": now,
                "events": events,
                "probe_states": new_states,
                "seen_news_links": seen_news_list,
            },
            f,
            ensure_ascii=False,
            indent=2,
        )


if __name__ == "__main__":
    main()
