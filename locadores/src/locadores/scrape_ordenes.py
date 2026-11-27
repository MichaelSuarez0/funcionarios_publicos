"""Rastreo de ÓRDENES DE SERVICIO a personas naturales (locadores) vía OCDS/OECE.

Versión async con concurrencia acotada.

Filtra adjudicaciones donde el proveedor es persona natural (RUC 10…) y el objeto
es un SERVICIO (no bien ni alquiler).

El RUC de persona natural embebe el DNI (10 + DNI + dígito): se guarda `dni` derivado
(solo si el RUC empieza por 10 y tiene 11 dígitos) y build_ordenes.py publica RUC y DNI
completos tal como los expone el OECE, con enlace al record OCDS (docs/LEGAL.md). El CSV
crudo no se versiona (se reconstruye con este barrido).

Resumable por página (data/ordenes.checkpoint.json). Append a data/ordenes_servicio.csv.

Concurrencia:
- Descarga --concurrency páginas en paralelo (asyncio + httpx.AsyncClient).
- Procesa y escribe EN ORDEN de página, por lotes, de modo que el checkpoint
  siempre significa "todas las páginas < N ya están procesadas".
- 404 o página vacía = fin de la paginación (la API parece tener un tope).
- Si una página falla tras todos los reintentos, se detiene ahí sin avanzar el
  checkpoint más allá de ella.

Uso: python scrape_ordenes_servicio_async.py --max-minutes 60 --concurrency 4
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import random
import time
from pathlib import Path

import httpx

BASE = "https://contratacionesabiertas.oece.gob.pe/api/v1/releases"
UA = "PeruTransparente/1.0 (+https://github.com/unimauro/peru-transparente)"
OUT = Path("data/ordenes_servicio.csv")
CKPT = Path("data/ordenes.checkpoint.json")
FIELDS = [
    "ocid",
    "entidad",
    "ruc",
    "dni",
    "proveedor",
    "monto",
    "moneda",
    "fecha",
    "descripcion",
]
EXCLUIR = ("ALQUILER", "ARRENDAMIENTO", "INMUEBLE", "LOCAL ", "VEHICUL")


def dni_de_ruc(ruc: str) -> str:
    return ruc[2:10] if len(ruc) == 11 and ruc.startswith("10") else ""


def clave(r: dict) -> tuple:
    """Identidad de una orden: (ocid, ruc, fecha, monto). El append entre corridas la repetía."""
    return (r.get("ocid", ""), r.get("ruc", ""), r.get("fecha", ""), r.get("monto", ""))


def normalizar_csv(path: Path = OUT) -> set:
    """Reescribe el CSV con las columnas actuales (rellena `dni` desde el RUC) y sin duplicados.

    Devuelve el conjunto de claves ya guardadas para que el barrido no vuelva a añadirlas.
    """
    if not path.exists() or path.stat().st_size == 0:
        return set()
    with path.open(encoding="utf-8", errors="ignore", newline="") as fh:
        rd = csv.DictReader(line.replace("\x00", "") for line in fh)
        cambia_cols = list(rd.fieldnames or []) != FIELDS
        filas, vistas, dup = [], set(), 0
        for r in rd:
            k = clave(r)
            if k in vistas:
                dup += 1
                continue
            vistas.add(k)
            fila = {f: r.get(f, "") for f in FIELDS}
            fila["dni"] = fila["dni"] or dni_de_ruc(fila["ruc"])
            filas.append(fila)
    if cambia_cols or dup:
        tmp = path.with_suffix(".csv.tmp")
        with tmp.open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=FIELDS)
            w.writeheader()
            w.writerows(filas)
        tmp.replace(path)
        print(
            f"  CSV normalizado: {len(filas)} filas"
            + (" · columnas actualizadas (dni)" if cambia_cols else "")
            + (f" · {dup} duplicadas eliminadas" if dup else "")
        )
    return vistas


async def fetch_page(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    page: int,
    page_size: int,
    retries: int,
) -> list | None:
    """Devuelve los releases de la página, [] si no hay más (vacía o 404),
    o None si falló tras todos los reintentos."""
    for attempt in range(1, retries + 1):
        try:
            async with sem:
                r = await client.get(BASE, params={"page": page, "pageSize": page_size})
            if r.status_code == 404:
                return []  # fin de la paginación
            r.raise_for_status()
            return r.json().get("releases", [])
        except Exception as e:
            wait = min(2**attempt, 60) + random.random()
            print(
                f"  pág {page} intento {attempt}/{retries}: {e!r}; reintento en {wait:.1f}s",
                flush=True,
            )
            await asyncio.sleep(wait)
    return None


def extract(rels: list, seen: set, guardadas: set) -> list[dict]:
    filas = []
    for r in rels:
        buyer = (r.get("buyer") or {}).get("name")
        mpc = (r.get("tender") or {}).get("mainProcurementCategory")
        if mpc != "services":
            continue
        for aw in r.get("awards", []) or []:
            val = aw.get("value") or {}
            items = aw.get("items", []) or [{}]
            desc = ((items[0].get("classification") or {}).get("description") or "")[
                :60
            ]
            if any(k in desc.upper() for k in EXCLUIR):
                continue
            for s in aw.get("suppliers", []) or []:
                ruc = str(s.get("id") or "").replace("PE-RUC-", "")
                if not ruc.startswith("10") or len(ruc) != 11:
                    continue
                k = (r.get("ocid"), ruc)
                if k in seen:
                    continue
                seen.add(k)
                fila = {
                    "ocid": r.get("ocid"),
                    "entidad": buyer,
                    "ruc": ruc,
                    "dni": dni_de_ruc(ruc),
                    "proveedor": s.get("name"),
                    "monto": val.get("amount"),
                    "moneda": val.get("currency"),
                    "fecha": aw.get("date"),
                    "descripcion": desc,
                }
                if (
                    clave({k2: "" if v is None else str(v) for k2, v in fila.items()})
                    in guardadas
                ):
                    continue  # ya estaba en el CSV de una corrida anterior
                filas.append(fila)
    return filas


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-minutes", type=float, default=0)
    ap.add_argument("--page-size", type=int, default=100)
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--retries", type=int, default=5)
    args = ap.parse_args()

    guardadas = normalizar_csv()
    page = json.loads(CKPT.read_text())["page"] if CKPT.exists() else 1
    deadline = time.monotonic() + args.max_minutes * 60 if args.max_minutes else None

    OUT.parent.mkdir(parents=True, exist_ok=True)
    write_header = not OUT.exists() or OUT.stat().st_size == 0
    seen: set = set()
    total = 0
    finished = False

    limits = httpx.Limits(
        max_connections=args.concurrency, max_keepalive_connections=args.concurrency
    )
    sem = asyncio.Semaphore(args.concurrency)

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
                batch = list(range(page, page + args.concurrency))
                results = await asyncio.gather(
                    *(
                        fetch_page(client, sem, p, args.page_size, args.retries)
                        for p in batch
                    )
                )

                # Procesar EN ORDEN para mantener el checkpoint consistente
                for p, rels in zip(batch, results):
                    if rels is None:  # falló: no avanzar más allá de p
                        print(f"✘ página {p} falló; se detiene aquí.")
                        finished = True
                        break
                    if not rels:  # vacía o 404: fin de los datos
                        print(f"  fin de datos en página {p}.")
                        finished = True
                        break
                    filas = extract(rels, seen, guardadas)
                    w.writerows(filas)
                    total += len(filas)
                    page = p + 1

                fh.flush()
                CKPT.write_text(json.dumps({"page": page}))
                print(
                    f"  hasta página {page - 1} · {total} locadores-servicio acumulados",
                    flush=True,
                )

    print(f"✔ {total} órdenes de servicio nuevas · próxima página {page}")


if __name__ == "__main__":
    asyncio.run(main())
