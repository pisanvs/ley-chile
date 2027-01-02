"""Unit tests for Issue #73 fixes:
1. fetch_normas._extract_edges_from_html: absolute/relative URLs restricted to <span class="n">
2. build_catalog.probe_leychile_tail & fetch_catalog: LeyChile tail probe when SPARQL stalls
3. build_history._collect_events: deferred-vigencia / unattributed versions in --append & rebuild
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import build_catalog as bc
import build_history as bh
import build_web_indexes as bwi
import fetch_normas as fn


# ---------------------------------------------------------------------------
# 1. fetch_normas: _HREF_RE & _extract_edges_from_html
# ---------------------------------------------------------------------------


def test_extract_edges_accepts_relative_and_absolute_urls_in_span_n():
    html_items = [
        {
            "t": (
                '<div class="p">Artículo 1.- Texto vigente. '
                '<span class="n">Ley 21850<br>Art. 1<br>'
                '<a href="https://www.bcn.cl/leychile/navegar?idNorma=1231000&amp;idParte=0&amp;idVersion=2026-11-01">Ley 21850</a>'
                "</span></div>"
            ),
            "h": [
                {
                    "t": (
                        '<span class="n">'
                        '<a href="/Navegar?idNorma=100500&idParte=1&idVersion=2020-05-01">Ley 21200</a>'
                        "</span>"
                    )
                },
                {
                    "t": (
                        '<span class="n">'
                        '<a href="navegar?idNorma=100501&idParte=2&idVersion=2021-01-15">Ley 21300</a>'
                        "</span>"
                    )
                },
            ],
        }
    ]
    edges = fn._extract_edges_from_html(html_items, self_id_norma=824)
    assert edges == [
        {"idNorma": 1231000, "fecha": "2026-11-01"},
        {"idNorma": 100500, "fecha": "2020-05-01"},
        {"idNorma": 100501, "fecha": "2021-01-15"},
    ]


def test_extract_edges_ignores_body_links_to_avoid_inverted_edges():
    """Links in <div class="p"> body text of a modifying law must NOT be extracted."""
    html_items = [
        {
            "t": (
                '<div class="p">Artículo 1.- Modifícase la '
                '<a href="https://www.bcn.cl/leychile/navegar?idNorma=21442&idParte=0&idVersion=2022-04-13">'
                "Ley N° 21.442</a> en el siguiente sentido:</div>"
            ),
            "h": [],
        }
    ]
    assert fn._extract_edges_from_html(html_items, self_id_norma=1231100) == []


def test_extract_edges_skips_self_reference_and_deduplicates():
    html_items = [
        {
            "t": (
                '<span class="n">'
                '<a href="https://www.bcn.cl/leychile/navegar?idNorma=999&idParte=0&idVersion=2026-01-01">self</a>'
                '<a href="https://www.bcn.cl/leychile/navegar?idNorma=555&idParte=0&idVersion=2026-02-01">first</a>'
                '<a href="https://www.bcn.cl/leychile/navegar?idNorma=555&idParte=1&idVersion=2026-03-01">dup</a>'
                "</span>"
            )
        }
    ]
    assert fn._extract_edges_from_html(html_items, self_id_norma=999) == [
        {"idNorma": 555, "fecha": "2026-02-01"}
    ]


# ---------------------------------------------------------------------------
# 2. build_catalog: LeyChile tail probe fallback
# ---------------------------------------------------------------------------


def _mock_norma_response(status: int, payload: dict | None = None):
    resp = MagicMock()
    resp.status_code = status
    if payload is not None:
        resp.json.return_value = payload
    else:
        resp.json.side_effect = ValueError("no json")
    return resp


def test_probe_leychile_tail_discovers_norms_and_stops_on_consecutive_misses():
    responses = {
        1227571: _mock_norma_response(
            200,
            {
                "metadatos": {
                    "tipos_numeros": [{"abreviacion": "LEY", "numero": "21838"}],
                    "fecha_publicacion": "2026-09-01",
                }
            },
        ),
        1227572: _mock_norma_response(500),  # gap
        1227573: _mock_norma_response(
            200,
            {
                "metadatos": {
                    "tipos_numeros": [{"abreviacion": "DTO", "numero": "12"}],
                    "fecha_publicacion": "2026-09-02",
                }
            },
        ),
        1227574: _mock_norma_response(500),
        1227575: _mock_norma_response(500),
    }
    session = MagicMock()
    session.get.side_effect = lambda url, params, headers, timeout: responses[params["idNorma"]]

    found = bc.probe_leychile_tail(
        1227571,
        max_consecutive_misses=2,
        session=session,
    )
    assert found == [
        {"idNorma": 1227571, "tipo": "ley", "fechaPublicacion": "2026-09-01"},
        {"idNorma": 1227573, "tipo": "dto", "fechaPublicacion": "2026-09-02"},
    ]
    assert session.get.call_count == 5


def test_probe_leychile_tail_stops_cleanly_on_transient_network_error(monkeypatch):
    monkeypatch.setattr(bc.time, "sleep", lambda _: None)
    session = MagicMock()
    session.get.side_effect = requests.ConnectionError("network down")

    found = bc.probe_leychile_tail(100, max_consecutive_misses=3, session=session)
    assert found == []


def test_fetch_catalog_merges_sparql_and_tail_probe(tmp_path, monkeypatch):
    sparql_bindings = [
        {
            "code": {"value": "1227570"},
            "tipo": {"value": "http://datos.bcn.cl/ontologies/bcn-norms#Ley"},
            "date": {"value": "2026-08-27"},
        }
    ]
    monkeypatch.setattr(bc, "_sparql_post", lambda query: sparql_bindings)
    monkeypatch.setattr(
        bc,
        "probe_leychile_tail",
        lambda start_id, max_consecutive_misses=200: [
            {"idNorma": start_id, "tipo": "ley", "fechaPublicacion": "2026-09-05"}
        ],
    )

    catalog = bc.fetch_catalog(tmp_path, probe_tail=True, max_consecutive_misses=5)
    assert [e["idNorma"] for e in catalog] == [1227570, 1227571]
    assert catalog[1]["fechaPublicacion"] == "2026-09-05"


# ---------------------------------------------------------------------------
# 3. build_history: deferred-vigencia / unattributed versions
# ---------------------------------------------------------------------------


def _make_node(numero: str, fecha_pub: str) -> dict:
    return {
        "numero": numero,
        "fechaPublicacion": fecha_pub,
        "titulo": f"DL {numero}",
        "tipo": "DL",
        "clasificacion": "sustantiva",
        "organismos": [],
        "vigencias": [{"desde": fecha_pub}],
        "derogado": False,
        "modificadaPor_edges": [],
    }


def _write_diffs(cache_dir: Path, id_norma: int, entries: list[dict]) -> None:
    diffs_dir = cache_dir / "diffs"
    diffs_dir.mkdir(parents=True, exist_ok=True)
    (diffs_dir / f"{id_norma}.json").write_text(json.dumps(entries), encoding="utf-8")


def _write_version(cache_dir: Path, id_norma: int, fecha: str, text: str) -> None:
    ver_dir = cache_dir / "versions" / str(id_norma)
    ver_dir.mkdir(parents=True, exist_ok=True)
    payload = {"html": [{"i": 1, "t": text}]}
    (ver_dir / f"{fecha}.json").write_text(json.dumps(payload), encoding="utf-8")


def test_deferred_version_without_modificador_included_in_append(tmp_path):
    cache_dir = tmp_path / "cache"
    graph = {"824": _make_node("824", "1974-12-31")}
    _write_diffs(
        cache_dir,
        824,
        [
            {"fecha": "1974-12-31", "modificadaPor": None, "diff": None},
            {"fecha": "2026-11-01", "modificadaPor": None, "diff": None},
        ],
    )
    _write_version(cache_dir, 824, "1974-12-31", "Texto original 1974")
    _write_version(cache_dir, 824, "2026-11-01", "Texto vigencia diferida 2026")

    # --append --from 2026-08-27 must NOT discard the 2026-11-01 deferred version
    events = bh._collect_events(
        graph,
        tmp_path,
        cache_dir=cache_dir,
        from_date="2026-08-27",
        today="2026-12-05",
    )
    assert len(events) == 1
    ev = events[0]
    assert ev.date == "2026-11-01"
    assert "modificada (2026-11-01)" in ev.subject
    assert bwi.real_date(subject=ev.subject, committer_date="1970-01-01") == "2026-11-01"
    texto_bytes = next(v for k, v in ev.files.items() if k.endswith("texto.md"))
    assert b"Texto vigencia diferida 2026" in texto_bytes


def test_deferred_version_does_not_overwrite_creation_commit(tmp_path):
    cache_dir = tmp_path / "cache"
    graph = {"824": _make_node("824", "1974-12-31")}
    _write_diffs(
        cache_dir,
        824,
        [
            {"fecha": "1974-12-31", "modificadaPor": None, "diff": None},
            {"fecha": "2026-11-01", "modificadaPor": None, "diff": None},
        ],
    )
    _write_version(cache_dir, 824, "1974-12-31", "Texto original 1974")
    _write_version(cache_dir, 824, "2026-11-01", "Texto vigencia diferida 2026")

    events = bh._collect_events(graph, tmp_path, cache_dir=cache_dir, today="2026-12-05")
    assert len(events) == 2
    by_date = {e.date: e for e in events}
    orig_texto = next(v for k, v in by_date["1974-12-31"].files.items() if k.endswith("texto.md"))
    new_texto = next(v for k, v in by_date["2026-11-01"].files.items() if k.endswith("texto.md"))
    assert b"Texto original 1974" in orig_texto
    assert b"Texto vigencia diferida 2026" in new_texto


def test_future_deferred_version_is_skipped_until_effective_date(tmp_path):
    cache_dir = tmp_path / "cache"
    graph = {"824": _make_node("824", "1974-12-31")}
    _write_diffs(
        cache_dir,
        824,
        [
            {"fecha": "1974-12-31", "modificadaPor": None, "diff": None},
            {"fecha": "2027-07-01", "modificadaPor": None, "diff": None},
        ],
    )
    _write_version(cache_dir, 824, "1974-12-31", "Texto original 1974")
    _write_version(cache_dir, 824, "2027-07-01", "Texto futuro 2027")

    events = bh._collect_events(
        graph,
        tmp_path,
        cache_dir=cache_dir,
        from_date="2026-08-27",
        today="2026-12-05",
    )
    assert events == []
