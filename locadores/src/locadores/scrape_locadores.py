"""Barre OCDS/OECE y extrae LOCADORES (proveedor persona natural, RUC 10…).

Versión async con concurrencia acotada.

- Descarga CONCURRENCY páginas en paralelo (asyncio + httpx.AsyncClient).
- Escribe el CSV y el checkpoint EN ORDEN de página, por lotes, de modo que
  el checkpoint siempre significa "todas las páginas < N ya están procesadas".
- Si una página falla tras todos los reintentos, se detiene ahí sin avanzar
  el checkpoint más allá de ella (la próxima corrida la reintenta).

Variables de entorno:
  LOC_MAX_MIN       minutos máximos de ejecución (0 = sin límite)
  LOC_CONCURRENCY   pedidos simultáneos (default 8)
  LOC_RETRIES       reintentos por página (default 5)
"""

from __future__ import annotations

import asyncio
import csv
import json
import os
import random
import time
from pathlib import Path

import httpx

BASE = "https://contratacionesabiertas.oece.gob.pe/api/v1/releases"
UA = "PeruTransparente/1.0 (+https://github.com/unimauro/peru-transparente)"
OUT = Path("data/locadores_ocds.csv")
CKPT = Path("data/locadores.checkpoint.json")
FIELDS = ["ocid", "entidad", "proveedor_ruc", "proveedor", "monto", "moneda", "fecha"]

CONCURRENCY = int(os.environ.get("LOC_CONCURRENCY", "4"))
RETRIES = int(os.environ.get("LOC_RETRIES", "5"))


async def fetch_page(
    client: httpx.AsyncClient, sem: asyncio.Semaphore, page: int
) -> list | None:
    """Devuelve la lista de releases de la página, [] si no hay más,
    o None si falló tras todos los reintentos."""
    for attempt in range(1, RETRIES + 1):
        try:
            async with sem:
                r = await client.get(BASE, params={"page": page, "pageSize": 100})
            if r.status_code == 404:
                return []  # fin de la paginación
            r.raise_for_status()
            return r.json().get("releases", [])
        except Exception as e:
            wait = min(30**attempt, 120) + random.random()
            print(
                f"  pág {page} intento {attempt}/{RETRIES}: {e!r}; "
                f"reintento en {wait:.1f}s",
                flush=True,
            )
            await asyncio.sleep(wait)
    return None


def extract_single(rels: list, seen: set) -> list[dict]:
    rows = []
    for r in rels:
        buyer = (r.get("buyer") or {}).get("name")
        for aw in r.get("awards", []):
            val = aw.get("value") or {}
            for s in aw.get("suppliers", []):
                ruc = (s.get("id") or "").replace("PE-RUC-", "")
                if not ruc.startswith("10"):
                    continue
                k = (r.get("ocid"), ruc)
                if k in seen:
                    continue
                seen.add(k)
                rows.append(
                    {
                        "ocid": r.get("ocid"),
                        "entidad": buyer,
                        "proveedor_ruc": ruc,
                        "proveedor": s.get("name"),
                        "monto": val.get("amount"),
                        "moneda": val.get("currency"),
                        "fecha": aw.get("date"),
                    }
                )
    return rows


async def main() -> None:
    start = json.loads(CKPT.read_text())["page"] if CKPT.exists() else 1
    max_minutes = float(os.environ.get("LOC_MAX_MIN", "0"))
    deadline = time.monotonic() + max_minutes * 60 if max_minutes else None

    OUT.parent.mkdir(parents=True, exist_ok=True)
    write_header = not OUT.exists() or OUT.stat().st_size == 0
    seen: set = set()
    total = 0
    page = start  # próxima página aún NO procesada
    finished = False

    limits = httpx.Limits(
        max_connections=CONCURRENCY, max_keepalive_connections=CONCURRENCY
    )
    sem = asyncio.Semaphore(CONCURRENCY)

    async with httpx.AsyncClient(
        timeout=60, headers={"User-Agent": UA}, limits=limits
    ) as client:
        with OUT.open("a", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=FIELDS)
            if write_header:
                w.writeheader()

            while not finished:
                if deadline and time.monotonic() > deadline:
                    break

                # Lote de páginas en paralelo
                batch = list(range(page, page + CONCURRENCY))
                results = await asyncio.gather(
                    *(fetch_page(client, sem, p) for p in batch)
                )

                # Procesar EN ORDEN para mantener el checkpoint consistente
                for p, rels in zip(batch, results):
                    if rels is None:  # falló: no avanzar más allá de p
                        print(f"✘ página {p} falló; se detiene aquí.")
                        finished = True
                        break
                    if not rels:  # página vacía: fin de los datos
                        finished = True
                        break
                    rows = extract_single(rels, seen)
                    w.writerows(rows)
                    total += len(rows)
                    page = p + 1

                fh.flush()
                CKPT.write_text(json.dumps({"page": page}))
                print(
                    f"  hasta página {page - 1} · {total} locadores "
                    f"acumulados (esta corrida)",
                    flush=True,
                )

    print(f"✔ {total} locadores nuevos · siguiente página {page}")


if __name__ == "__main__":
    asyncio.run(main())
