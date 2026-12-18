import json
import os
import urllib.parse
import urllib.request
from datetime import datetime, timezone

CF_API_TOKEN = os.environ.get("CF_API_TOKEN", "").strip()
OUTPUT_FILE = "outages.json"

OPERATORS = {
    "MEO": 3243,
    "NOS": 2860,
    "Vodafone": 12353,
    "DIGI": 210118,
}


def fetch_operator(op_name, asn):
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


def main():
    now = datetime.now(timezone.utc).isoformat()
    all_outages = []
    errors = []

    if not CF_API_TOKEN:
        errors.append("CF_API_TOKEN não configurado nos Secrets do repositório.")
    else:
        for op_name, asn in OPERATORS.items():
            try:
                all_outages.extend(fetch_operator(op_name, asn))
            except Exception as e:
                errors.append(f"{op_name} (AS{asn}): {e}")

    all_outages.sort(key=lambda x: x.get("date_start") or "", reverse=True)

    payload = {
        "updated_at": now,
        "outages": all_outages,
        "errors": errors,
    }

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
