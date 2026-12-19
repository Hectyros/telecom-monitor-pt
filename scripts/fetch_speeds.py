import json
import math
import os
import shutil
import tempfile
import urllib.request
from datetime import datetime, timezone

try:
    import pyarrow.parquet as pq
except ImportError:
    pq = None

OUTPUT_FILE = "speed_data.json"
OOKLA_BASE = "https://ookla-open-data.s3.amazonaws.com/parquet/performance"

# Tamanho da célula de agregação (graus). 0.05° ≈ 5,5 km N-S × 4,3 km E-O em Portugal.
# Agregar em vez de escolher os quadrados com mais testes cobre também o interior.
CELL_DEG = 0.05
MIN_TESTS_PER_CELL = 3

# Contorno aproximado de Portugal Continental (lon, lat). A costa está ligeiramente
# afastada para o mar para não perder quadrados costeiros; a fronteira terrestre
# segue o Minho, a raia, o Guadiana e a fronteira de facto em Olivença.
PT_MAINLAND_POLYGON = [
    (-8.95, 41.88), (-8.87, 41.93), (-8.75, 42.00), (-8.64, 42.04), (-8.50, 42.08),
    (-8.32, 42.11), (-8.20, 42.15), (-8.13, 42.06), (-8.08, 41.85), (-7.92, 41.88),
    (-7.70, 41.91), (-7.55, 41.86), (-7.42, 41.82), (-7.20, 41.88), (-7.03, 41.95),
    (-6.86, 41.95), (-6.60, 41.95), (-6.53, 41.87), (-6.55, 41.67), (-6.33, 41.66),
    (-6.19, 41.58), (-6.32, 41.40), (-6.49, 41.29), (-6.69, 41.22), (-6.82, 41.04),
    (-6.93, 41.02), (-6.81, 40.85), (-6.84, 40.58), (-6.80, 40.34), (-6.86, 40.27),
    (-6.95, 40.11), (-6.88, 40.03), (-6.93, 39.94), (-6.88, 39.87), (-7.02, 39.69), (-7.33, 39.64),
    (-7.53, 39.67), (-7.40, 39.50), (-7.26, 39.43), (-7.20, 39.25), (-7.10, 39.10),
    (-7.03, 38.98), (-7.04, 38.87), (-7.13, 38.77), (-7.26, 38.72), (-7.27, 38.60),
    (-7.31, 38.45), (-7.20, 38.33), (-7.10, 38.19), (-6.95, 38.20), (-6.98, 38.08),
    (-7.12, 38.01), (-7.27, 38.00), (-7.33, 37.88), (-7.43, 37.75), (-7.51, 37.60),
    (-7.45, 37.42), (-7.41, 37.30), (-7.40, 37.17),
    # Costa sul (Algarve) e oeste, afastada ~5-10 km para o mar
    (-7.55, 37.08), (-7.90, 36.92), (-8.30, 37.03), (-8.65, 37.02), (-9.05, 36.95),
    (-9.00, 37.30), (-8.95, 37.70), (-8.98, 38.00), (-8.95, 38.40), (-9.28, 38.38),
    (-9.35, 38.65), (-9.58, 38.75), (-9.55, 39.05), (-9.50, 39.38), (-9.20, 39.65),
    (-8.98, 40.05), (-8.85, 40.50), (-8.78, 40.85), (-8.75, 41.15), (-8.85, 41.45),
    (-8.95, 41.70),
]


def point_in_polygon(lon, lat, polygon=PT_MAINLAND_POLYGON):
    inside = False
    n = len(polygon)
    j = n - 1
    for i in range(n):
        xi, yi = polygon[i]
        xj, yj = polygon[j]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


LON_MIN = min(p[0] for p in PT_MAINLAND_POLYGON)
LON_MAX = max(p[0] for p in PT_MAINLAND_POLYGON)
LAT_MIN = min(p[1] for p in PT_MAINLAND_POLYGON)
LAT_MAX = max(p[1] for p in PT_MAINLAND_POLYGON)


def candidate_quarters(today=None, count=6):
    """Últimos `count` trimestres, do mais recente para o mais antigo."""
    today = today or datetime.now(timezone.utc)
    year, q = today.year, (today.month - 1) // 3 + 1
    out = []
    for _ in range(count):
        out.append((year, q))
        q -= 1
        if q == 0:
            year, q = year - 1, 4
    return out


def find_latest_ookla_url(service_type):
    for year, q in candidate_quarters():
        month = (q - 1) * 3 + 1
        date_str = f"{year}-{month:02d}-01"
        url = (
            f"{OOKLA_BASE}/type={service_type}/year={year}/quarter={q}/"
            f"{date_str}_performance_{service_type}_tiles.parquet"
        )
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "telecom-monitor-pt/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                if resp.status == 200:
                    return url, f"{year}-Q{q}"
        except Exception:
            continue
    return None, None


def quadkey_to_latlon(quadkey):
    """Converte um quadkey Bing Maps para (latitude, longitude) do centro."""
    tile_x = 0
    tile_y = 0
    level = len(quadkey)
    for i in range(level, 0, -1):
        mask = 1 << (i - 1)
        digit = quadkey[level - i]
        if digit in "13":
            tile_x |= mask
        if digit in "23":
            tile_y |= mask
    n = 2.0 ** level
    lon = (tile_x + 0.5) / n * 360.0 - 180.0
    lat = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * (tile_y + 0.5) / n))))
    return lat, lon


def extract_ookla_pt_cells(service_type):
    """Descarrega o Parquet global da Ookla e agrega os quadrados de Portugal em células."""
    if pq is None:
        return [], None, "pyarrow não instalado"

    url, quarter_label = find_latest_ookla_url(service_type)
    if not url:
        return [], None, f"Nenhum ficheiro Ookla encontrado para {service_type}"

    try:
        with tempfile.NamedTemporaryFile(suffix=".parquet") as tmp:
            req = urllib.request.Request(url, headers={"User-Agent": "telecom-monitor-pt/1.0"})
            with urllib.request.urlopen(req, timeout=300) as resp:
                shutil.copyfileobj(resp, tmp, length=4 * 1024 * 1024)
            tmp.flush()

            cells = {}
            pf = pq.ParquetFile(tmp.name)
            columns = ["quadkey", "avg_d_kbps", "avg_u_kbps", "avg_lat_ms", "tests"]
            for batch in pf.iter_batches(batch_size=500_000, columns=columns):
                d = batch.to_pydict()
                for qk, dk, uk, lat_ms, tests in zip(
                    d["quadkey"], d["avg_d_kbps"], d["avg_u_kbps"], d["avg_lat_ms"], d["tests"]
                ):
                    lat, lon = quadkey_to_latlon(qk)
                    if not (LAT_MIN <= lat <= LAT_MAX and LON_MIN <= lon <= LON_MAX):
                        continue
                    if not point_in_polygon(lon, lat):
                        continue
                    tests = int(tests or 0)
                    if tests <= 0:
                        continue
                    key = (math.floor(lat / CELL_DEG), math.floor(lon / CELL_DEG))
                    c = cells.setdefault(key, [0, 0.0, 0.0, 0.0, 0])
                    c[0] += tests
                    c[1] += (dk or 0) * tests
                    c[2] += (uk or 0) * tests
                    c[3] += (lat_ms or 0) * tests
                    c[4] += 1

        out = []
        for (iy, ix), (tests, d_sum, u_sum, l_sum, n_tiles) in cells.items():
            if tests < MIN_TESTS_PER_CELL:
                continue
            out.append({
                "lat": round((iy + 0.5) * CELL_DEG, 4),
                "lon": round((ix + 0.5) * CELL_DEG, 4),
                "d_mbps": round(d_sum / tests / 1000.0, 1),
                "u_mbps": round(u_sum / tests / 1000.0, 1),
                "lat_ms": int(round(l_sum / tests)),
                "tests": tests,
                "tiles": n_tiles,
            })
        out.sort(key=lambda c: (c["lat"], c["lon"]))
        return out, quarter_label, None
    except Exception as e:
        return [], quarter_label, f"Erro Ookla {service_type}: {e}"


def main():
    now = datetime.now(timezone.utc).isoformat()
    errors = []

    fixed_cells, fixed_q, err_f = extract_ookla_pt_cells("fixed")
    if err_f:
        errors.append(err_f)

    mobile_cells, mobile_q, err_m = extract_ookla_pt_cells("mobile")
    if err_m:
        errors.append(err_m)

    output = {
        "updated_at": now,
        "ookla": {
            "cell_deg": CELL_DEG,
            "fixed_quarter": fixed_q,
            "mobile_quarter": mobile_q,
            "fixed_count": len(fixed_cells),
            "mobile_count": len(mobile_cells),
            "fixed_tiles": fixed_cells,
            "mobile_tiles": mobile_cells,
        },
        "errors": errors,
    }

    # Se a recolha falhou por completo, mantém-se o ficheiro anterior em vez de o esvaziar.
    if not fixed_cells and not mobile_cells and os.path.exists(OUTPUT_FILE):
        print(f"Sem dados novos; {OUTPUT_FILE} mantido. Erros: {errors}")
        raise SystemExit(1)

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, separators=(",", ":"))

    print(f"Guardado {OUTPUT_FILE}: {len(fixed_cells)} células fixa, {len(mobile_cells)} móvel. Erros: {errors}")


if __name__ == "__main__":
    main()
