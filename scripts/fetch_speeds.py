import io
import json
import os
import urllib.request
from datetime import datetime, timezone

try:
    import pyarrow.parquet as pq
except ImportError:
    pq = None

OUTPUT_FILE = "speed_data.json"

# Caixa geográfica aproximada de Portugal Continental (evita ficheiros gigantes no GitHub)
PT_BOUNDS = {
    "min_lat": 36.9,
    "max_lat": 42.2,
    "min_lon": -9.6,
    "max_lon": -6.1,
}

# URLs públicos S3 do Ookla Open Data (atualização trimestral)
# Tenta o trimestre mais recente disponível
OOKLA_BASE = "https://ookla-open-data.s3.amazonaws.com/parquet/performance"
CANDIDATE_QUARTERS = [
    (2026, 3),
    (2026, 2),
    (2026, 1),
    (2025, 4),
    (2025, 3),
]

# Referência estrutural NET.mede / ANACOM (atualizada manualmente ou via CSV público quando disponível)
ANACOM_REFERENCE = {
    "source": "NET.mede / ANACOM (referência agregada nacional)",
    "note": "Valores indicativos para comparação relativa entre operadores em Portugal.",
    "operators": [
        {"operator": "MEO", "fixed_down_mbps": None, "mobile_down_mbps": None, "asn": 3243},
        {"operator": "NOS", "fixed_down_mbps": None, "mobile_down_mbps": None, "asn": 2860},
        {"operator": "Vodafone", "fixed_down_mbps": None, "mobile_down_mbps": None, "asn": 12353},
        {"operator": "DIGI", "fixed_down_mbps": None, "mobile_down_mbps": None, "asn": 210118},
    ],
}


def find_latest_ookla_url(service_type):
    """Encontra o trimestre mais recente disponível no S3 da Ookla."""
    for year, q in CANDIDATE_QUARTERS:
        month = (q - 1) * 3 + 1
        date_str = f"{year}-{month:02d}-01"
        url = f"{OOKLA_BASE}/type={service_type}/year={year}/quarter={q}/{date_str}_performance_{service_type}_tiles.parquet"
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "telecom-monitor-pt/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                if resp.status == 200:
                    return url, f"{year}-Q{q}"
        except Exception:
            continue
    return None, None


def extract_ookla_pt_tiles(service_type, max_tiles=1500):
    """Lê os tiles Parquet da Ookla e devolve apenas os de Portugal."""
    if pq is None:
        return [], None, "pyarrow não instalado"

    url, quarter_label = find_latest_ookla_url(service_type)
    if not url:
        return [], None, f"Nenhum ficheiro Ookla encontrado para {service_type}"

    try:
        req = urllib.request.Request(url, headers={"User-Agent": "telecom-monitor-pt/1.0"})
        with urllib.request.urlopen(req, timeout=90) as resp:
            raw_bytes = resp.read()

        table = pq.read_table(
            io.BytesIO(raw_bytes),
            columns=["quadkey", "avg_d_kbps", "avg_u_kbps", "avg_lat_ms", "tests", "devices"],
        )

        # Converter quadkey para lat/lon do centro do tile
        df_dict = table.to_pydict()
        n = len(df_dict["quadkey"])
        tiles = []

        for i in range(n):
            qk = df_dict["quadkey"][i]
            lat, lon = quadkey_to_latlon(qk)
            if (
                PT_BOUNDS["min_lat"] <= lat <= PT_BOUNDS["max_lat"]
                and PT_BOUNDS["min_lon"] <= lon <= PT_BOUNDS["max_lon"]
            ):
                tests = int(df_dict["tests"][i] or 0)
                if tests < 2:
                    continue
                tiles.append({
                    "lat": round(lat, 5),
                    "lon": round(lon, 5),
                    "d_mbps": round((df_dict["avg_d_kbps"][i] or 0) / 1000.0, 1),
                    "u_mbps": round((df_dict["avg_u_kbps"][i] or 0) / 1000.0, 1),
                    "lat_ms": int(df_dict["avg_lat_ms"][i] or 0),
                    "tests": tests,
                    "type": service_type,
                })

        # Priorizar os quadrados com mais testes para manter o JSON leve no GitHub Pages
        tiles.sort(key=lambda x: x["tests"], reverse=True)
        return tiles[:max_tiles], quarter_label, None
    except Exception as e:
        return [], quarter_label, f"Erro Ookla {service_type}: {e}"


def quadkey_to_latlon(quadkey):
    """Converte um quadkey Bing Maps para (latitude, longitude) do centro."""
    tile_x = 0
    tile_y = 0
    level = len(quadkey)
    for i in range(level, 0, -1):
        mask = 1 << (i - 1)
        digit = quadkey[level - i]
        if digit == "1":
            tile_x |= mask
        elif digit == "2":
            tile_y |= mask
        elif digit == "3":
            tile_x |= mask
            tile_y |= mask

    n = 2.0 ** level
    lon = (tile_x + 0.5) / n * 360.0 - 180.0
    lat_rad = math_atan_sinh(3.141592653589793 * (1.0 - 2.0 * (tile_y + 0.5) / n))
    lat = lat_rad * 180.0 / 3.141592653589793
    return lat, lon


def math_atan_sinh(x):
    import math
    return math.atan(math.sinh(x))


def main():
    now = datetime.now(timezone.utc).isoformat()
    errors = []

    fixed_tiles, fixed_q, err_f = extract_ookla_pt_tiles("fixed", max_tiles=1200)
    if err_f:
        errors.append(err_f)

    mobile_tiles, mobile_q, err_m = extract_ookla_pt_tiles("mobile", max_tiles=1200)
    if err_m:
        errors.append(err_m)

    # M-Lab via BigQuery (só ativa se houver credenciais GCP nos Secrets)
    mlab_status = "Inativo (requer GCP_SERVICE_ACCOUNT_KEY nos Secrets para consultar BigQuery)"
    if os.environ.get("GCP_SERVICE_ACCOUNT_KEY", "").strip():
        mlab_status = "Credencial detetada — pronto para ativar consulta BigQuery."

    output = {
        "updated_at": now,
        "ookla": {
            "fixed_quarter": fixed_q,
            "mobile_quarter": mobile_q,
            "fixed_count": len(fixed_tiles),
            "mobile_count": len(mobile_tiles),
            "fixed_tiles": fixed_tiles,
            "mobile_tiles": mobile_tiles,
        },
        "mlab": {
            "status": mlab_status,
            "results": [],
        },
        "anacom_reference": ANACOM_REFERENCE,
        "errors": errors,
    }

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False)

    print(f"Guardado {OUTPUT_FILE}: {len(fixed_tiles)} fixa, {len(mobile_tiles)} móvel. Erros: {errors}")


if __name__ == "__main__":
    main()
