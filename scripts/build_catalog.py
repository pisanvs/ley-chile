"""
Build a complete catalog of all Chilean legal norms from BCN SPARQL.

Writes {DATA_ROOT}/catalog.json in this format:
  {
    "entries":    [{"idNorma": 235507, "tipo": "ley", "fechaPublicacion": "..."}, ...],
    "last_code":  358221,         # keyset cursor for resume
    "complete":   true,           # true once the whole catalog has been fetched
    "fetched_at": "2026-07-17T..."# ISO-8601 UTC timestamp of the last BCN fetch
  }

`fetched_at` is the authoritative staleness signal.  File mtime is NOT reliable:
CI restores catalog.json from a cache branch with `cp`, which resets the mtime to
"now" on every run, so an mtime-based age is permanently ~0 and the catalog is
never re-queried.  Age is therefore computed from this embedded timestamp.

A run that is killed mid-fetch (e.g. GitHub Actions 6-hour wall) checkpoints its
partial state every CHECKPOINT_EVERY_PAGES SPARQL pages, so the next run resumes
from the saved cursor instead of restarting from scratch.

Backward compatibility: a plain JSON array is still accepted on read and treated
as a complete catalog.

Usage:
    python scripts/build_catalog.py [--force] [--data-root PATH]
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

# Add scripts dir to path so we can import utils
sys.path.insert(0, str(Path(__file__).resolve().parent))
from utils import detect_data_root, tipo_slug

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

BCN_SPARQL = "https://datos.bcn.cl/sparql"
LEYCHILE_NORMA_URL = "https://nuevo.leychile.cl/servicios/Navegar/get_norma_json"
LEYCHILE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "es-CL,es;q=0.9,en;q=0.8",
    "X-Requested-With": "XMLHttpRequest",
}
CATALOG_FILE = "catalog.json"
# Refresh the catalog daily.  Chilean normas are published ~daily, and the BCN
# SPARQL fetch is keyset-paginated (cheap on the tail — it only pulls codes
# beyond last_code), so a daily re-query is safe and keeps ingest current.
CATALOG_MAX_AGE_DAYS = 1
SPARQL_PAGE_SIZE = 500
PROBE_MAX_CONSECUTIVE_MISSES = 200
LOG_EVERY = 2000
CHECKPOINT_EVERY_PAGES = 10  # ~5000 entries per checkpoint

# ---------------------------------------------------------------------------
# SPARQL query — keyset pagination by leychileCode, no OFFSET
# ---------------------------------------------------------------------------

_CATALOG_QUERY = """\
PREFIX bcn: <http://datos.bcn.cl/ontologies/bcn-norms#>
PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>
SELECT DISTINCT ?code ?tipo ?date WHERE {{
  ?s bcn:leychileCode ?code .
  FILTER(xsd:integer(?code) > {last_code})
  OPTIONAL {{ ?s bcn:type ?t . BIND(STR(?t) AS ?tipo) }}
  OPTIONAL {{ ?s bcn:publishDate ?date }}
}}
ORDER BY xsd:integer(?code)
LIMIT {limit}
"""


# ---------------------------------------------------------------------------
# HTTP / SPARQL helpers
# ---------------------------------------------------------------------------

def _sparql_post(query: str, retries: int = 4) -> list[dict]:
    """Execute a SPARQL SELECT query via POST; return bindings list."""
    delay = 10.0
    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            resp = requests.post(
                BCN_SPARQL,
                data={"query": query, "format": "application/json"},
                headers={"User-Agent": "ley-chile/2.0"},
                timeout=90,
            )
            resp.raise_for_status()
            return resp.json()["results"]["bindings"]
        except Exception as exc:
            last_exc = exc
            log.warning("SPARQL attempt %d/%d failed: %s", attempt + 1, retries, exc)
            if attempt + 1 < retries:
                retry_after = 0
                if hasattr(exc, "response") and exc.response is not None:
                    try:
                        retry_after = int(exc.response.headers.get("Retry-After", 0))
                    except (ValueError, TypeError):
                        pass
                wait = max(delay, retry_after)
                log.info("  Retrying in %.0fs ...", wait)
                time.sleep(wait)
                delay = min(delay * 2, 120)
    raise RuntimeError(f"SPARQL query failed after {retries} attempts: {last_exc}")


# ---------------------------------------------------------------------------
# Catalog fetch
# ---------------------------------------------------------------------------

def _parse_tipo(tipo_uri: str) -> str:
    """Extract the short tipo slug from a BCN tipo URI."""
    if not tipo_uri:
        return "otras"
    fragment = tipo_uri.split("#")[-1] if "#" in tipo_uri else tipo_uri.split("/")[-1]
    return tipo_slug(fragment) or "otras"


def probe_leychile_tail(
    start_id: int,
    max_consecutive_misses: int = PROBE_MAX_CONSECUTIVE_MISSES,
    max_probes: int | None = None,
    session: requests.Session | None = None,
    request_delay: float = 0.0,
) -> list[dict]:
    """Probe LeyChile get_norma_json sequentially from start_id for norms beyond SPARQL.

    Stops after max_consecutive_misses consecutive permanent misses (HTTP 404/500
    or responses without metadatos), or after max_probes attempts if set.
    Transient network/rate-limit errors are retried briefly and stop probing
    cleanly without advancing consecutive_misses.
    """
    if start_id <= 0 or max_consecutive_misses <= 0:
        return []

    own_session = session is None
    sess = session or requests.Session()
    discovered: list[dict] = []
    consecutive_misses = 0
    probed = 0
    id_norma = start_id

    try:
        while consecutive_misses < max_consecutive_misses:
            if max_probes is not None and probed >= max_probes:
                break
            probed += 1

            resp = None
            transient_failed = False
            for attempt in range(3):
                try:
                    resp = sess.get(
                        LEYCHILE_NORMA_URL,
                        params={
                            "idNorma": id_norma,
                            "idVersion": "",
                            "idLey": "",
                            "tipoVersion": "",
                            "cve": "",
                            "agrupa_partes": "1",
                            "r": "",
                        },
                        headers={
                            **LEYCHILE_HEADERS,
                            "Referer": f"https://www.leychile.cl/Navegar?idNorma={id_norma}",
                        },
                        timeout=30,
                    )
                    if resp.status_code in (429, 502, 503, 504):
                        if attempt < 2:
                            time.sleep(2 ** attempt)
                            continue
                        transient_failed = True
                    break
                except requests.RequestException as exc:
                    log.warning("LeyChile probe failed for idNorma=%d: %s", id_norma, exc)
                    if attempt < 2:
                        time.sleep(2 ** attempt)
                        continue
                    transient_failed = True
                    break

            if transient_failed or resp is None:
                log.warning(
                    "Stopping LeyChile tail probe at idNorma=%d after transient errors",
                    id_norma,
                )
                break

            if resp.status_code == 200:
                try:
                    data = resp.json()
                except ValueError:
                    data = None
                meta = data.get("metadatos") if isinstance(data, dict) else None
                if isinstance(meta, dict):
                    tipos_numeros = meta.get("tipos_numeros") or []
                    tipo_abr = (
                        (tipos_numeros[0].get("abreviacion") or "")
                        if tipos_numeros
                        else ""
                    )
                    tipo = tipo_slug(tipo_abr) or "otras"
                    fecha_raw = meta.get("fecha_publicacion") or ""
                    fecha = fecha_raw[:10] if fecha_raw else ""
                    discovered.append(
                        {
                            "idNorma": id_norma,
                            "tipo": tipo,
                            "fechaPublicacion": fecha,
                        }
                    )
                    consecutive_misses = 0
                else:
                    consecutive_misses += 1
            else:
                consecutive_misses += 1

            id_norma += 1
            if request_delay > 0:
                time.sleep(request_delay)
    finally:
        if own_session:
            sess.close()

    return discovered


def fetch_catalog(
    data_root: Path,
    resume_state: dict | None = None,
    *,
    probe_tail: bool = True,
    max_consecutive_misses: int = PROBE_MAX_CONSECUTIVE_MISSES,
) -> list[dict]:
    """
    Paginate through BCN SPARQL to collect ALL norma types, then optionally
    probe LeyChile get_norma_json beyond last_code to catch norms missing from
    a stalled SPARQL endpoint.
    Uses keyset pagination (FILTER code > last_code) to avoid Virtuoso timeouts.

    Checkpoints partial state to catalog.json every CHECKPOINT_EVERY_PAGES pages
    so a killed run resumes exactly where it left off.

    Returns list of {idNorma, tipo, fechaPublicacion} sorted by idNorma.
    """
    seen: dict[int, dict] = {}
    last_code = 0
    pages_since_checkpoint = 0
    last_log_count = 0

    if resume_state and not resume_state.get("complete", False):
        for entry in resume_state.get("entries", []):
            seen[int(entry["idNorma"])] = entry
        last_code = int(resume_state.get("last_code", 0))
        log.info(
            "Resuming from %d existing entries, cursor last_code=%d",
            len(seen), last_code,
        )

    while True:
        query = _CATALOG_QUERY.format(last_code=last_code, limit=SPARQL_PAGE_SIZE)
        bindings = _sparql_post(query)

        if not bindings:
            break

        for row in bindings:
            code_val = row.get("code", {}).get("value", "")
            if not code_val or not code_val.isdigit():
                continue

            id_norma = int(code_val)
            if id_norma in seen:
                continue

            tipo_uri = row.get("tipo", {}).get("value", "")
            tipo = _parse_tipo(tipo_uri)

            fecha_raw = row.get("date", {}).get("value", "")
            fecha = fecha_raw[:10] if fecha_raw else ""

            seen[id_norma] = {
                "idNorma": id_norma,
                "tipo": tipo,
                "fechaPublicacion": fecha,
            }

        # Advance keyset cursor
        last_code = max(
            (int(r["code"]["value"])
             for r in bindings
             if r.get("code", {}).get("value", "").isdigit()),
            default=last_code
        )

        count = len(seen)
        if count - last_log_count >= LOG_EVERY:
            log.info("  … %d entries fetched (last_code=%d)", count, last_code)
            last_log_count = count

        pages_since_checkpoint += 1
        if pages_since_checkpoint >= CHECKPOINT_EVERY_PAGES:
            entries = sorted(seen.values(), key=lambda e: e["idNorma"])
            save_catalog_state(data_root, entries, last_code=last_code, complete=False)
            pages_since_checkpoint = 0

        if len(bindings) < SPARQL_PAGE_SIZE:
            break  # last page

        time.sleep(1.0)  # respect the endpoint's rate limit

    if probe_tail and last_code > 0:
        log.info(
            "Probing LeyChile get_norma_json tail from idNorma=%d (max_misses=%d) ...",
            last_code + 1, max_consecutive_misses,
        )
        tail_entries = probe_leychile_tail(
            last_code + 1,
            max_consecutive_misses=max_consecutive_misses,
        )
        added = 0
        for entry in tail_entries:
            id_norma = int(entry["idNorma"])
            if id_norma not in seen:
                seen[id_norma] = entry
                added += 1
        if added:
            log.info("LeyChile tail probe discovered %d new normas beyond SPARQL", added)

    catalog = sorted(seen.values(), key=lambda e: e["idNorma"])
    log.info("Catalog complete: %d normas", len(catalog))
    return catalog


# ---------------------------------------------------------------------------
# I/O helpers
# ---------------------------------------------------------------------------

def _catalog_path(data_root: Path) -> Path:
    return data_root / CATALOG_FILE


def age_days_from_fetched_at(fetched_at: str | None) -> float:
    """Return the age in days of an ISO-8601 `fetched_at` timestamp.

    Returns +inf when the timestamp is missing or unparseable, which callers
    treat as "stale" — a legacy catalog written before `fetched_at` existed,
    or a corrupt value, forces a refresh rather than silently freezing.
    """
    if not fetched_at:
        return float("inf")
    try:
        dt = datetime.fromisoformat(fetched_at.replace("Z", "+00:00"))
    except ValueError:
        return float("inf")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds() / 86400


def catalog_age_days(data_root: Path) -> float:
    """Age of the catalog in days, computed from its embedded `fetched_at`.

    NOT file mtime — see the module docstring for why mtime lies in CI.
    """
    return age_days_from_fetched_at(load_catalog_state(data_root).get("fetched_at"))


# Backward-compatible alias (kept for any external callers).
_catalog_age_days = catalog_age_days


def load_catalog_state(data_root: Path) -> dict:
    """Return {entries, last_code, complete, fetched_at}. Old plain-list format is treated as complete."""
    p = _catalog_path(data_root)
    if not p.exists():
        return {"entries": [], "last_code": 0, "complete": False, "fetched_at": None}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        log.warning("Failed to load %s: %s", p, exc)
        return {"entries": [], "last_code": 0, "complete": False, "fetched_at": None}
    if isinstance(raw, list):
        return {"entries": raw, "last_code": 0, "complete": True, "fetched_at": None}
    return {
        "entries": raw.get("entries", []),
        "last_code": int(raw.get("last_code", 0)),
        "complete": bool(raw.get("complete", False)),
        "fetched_at": raw.get("fetched_at"),
    }


def load_catalog(data_root: Path) -> list[dict]:
    """Convenience: just the entries (matches the prior public API)."""
    return load_catalog_state(data_root).get("entries", [])


def save_catalog_state(
    data_root: Path,
    entries: list[dict],
    last_code: int,
    complete: bool,
) -> None:
    p = _catalog_path(data_root)
    tmp = p.with_suffix(".tmp")
    payload = {
        "entries": entries,
        "last_code": last_code,
        "complete": complete,
        # Authoritative staleness signal — survives the CI `cp` that resets mtime.
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)
    status = "complete" if complete else f"partial (cursor={last_code})"
    log.info("Wrote %d entries to %s [%s]", len(entries), p, status)


def save_catalog(catalog: list[dict], data_root: Path) -> None:
    """Backward-compatible wrapper: saves as complete."""
    last_code = max((int(e["idNorma"]) for e in catalog), default=0)
    save_catalog_state(data_root, catalog, last_code=last_code, complete=True)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Fetch a complete BCN SPARQL catalog of all Chilean legal norms."
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-fetch even if catalog.json is recent (< 7 days old) and complete.",
    )
    parser.add_argument(
        "--data-root",
        metavar="PATH",
        help="Override DATA_ROOT (default: auto-detect via detect_data_root()).",
    )
    parser.add_argument(
        "--no-probe",
        action="store_true",
        help="Disable LeyChile get_norma_json tail probing after SPARQL.",
    )
    parser.add_argument(
        "--max-consecutive-misses",
        type=int,
        default=PROBE_MAX_CONSECUTIVE_MISSES,
        help="Stop tail probing after this many consecutive missing idNormas.",
    )
    args = parser.parse_args()

    data_root = Path(args.data_root).resolve() if args.data_root else detect_data_root()
    log.info("DATA_ROOT: %s", data_root)

    state = load_catalog_state(data_root)
    age = age_days_from_fetched_at(state.get("fetched_at"))

    if not args.force and state["complete"] and age < CATALOG_MAX_AGE_DAYS:
        log.info(
            "catalog.json is %.1f days old (%d entries, complete) — skipping fetch. "
            "Use --force to re-fetch.",
            age, len(state["entries"]),
        )
        return

    if not _catalog_path(data_root).exists():
        log.info("catalog.json not found — fetching from BCN SPARQL ...")
    elif not state["complete"]:
        log.info(
            "catalog.json is partial (%d entries, cursor=%d) — resuming ...",
            len(state["entries"]), state["last_code"],
        )
    else:
        log.info("catalog.json is %.1f days old — refreshing ...", age)

    resume_state = None if args.force else state
    catalog = fetch_catalog(
        data_root,
        resume_state=resume_state,
        probe_tail=not args.no_probe,
        max_consecutive_misses=args.max_consecutive_misses,
    )
    if not catalog:
        log.error("SPARQL returned no results — aborting")
        sys.exit(1)

    last_code = max((int(e["idNorma"]) for e in catalog), default=0)
    save_catalog_state(data_root, catalog, last_code=last_code, complete=True)


if __name__ == "__main__":
    main()
