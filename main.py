"""Leer CSV, validar las filas y calcular totales con SQLite."""

from __future__ import annotations

import argparse
import csv
import html
import io
import sqlite3
import sys
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data" / "sample.csv"
MAX_AMOUNT = Decimal("999999999.99")
MONTHS = (
    "enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre"
).split()


class DataError(ValueError):
    """El archivo no tiene los datos esperados."""


@dataclass(frozen=True)
class Entry:
    name: str
    category: str
    amount_cents: int
    supplier: str = ""
    month: str = ""


def cents(value: str, *, positive: bool = False) -> int:
    try:
        amount = Decimal(value.strip())
        if not amount.is_finite() or abs(amount) > MAX_AMOUNT:
            raise ValueError
        rounded = amount.quantize(Decimal("0.01"))
        if rounded != amount or (positive and amount <= 0):
            raise ValueError
        return int(rounded * 100)
    except (InvalidOperation, ValueError) as exc:
        rule = "positivo, " if positive else ""
        raise DataError(
            f"el monto debe ser {rule}finito, de hasta dos decimales "
            "y no superar 999999999.99 en valor absoluto"
        ) from exc


def load_rows(path: Path, *, invoices: bool = False) -> list[Entry]:
    required = (
        ["numero", "proveedor", "fecha", "categoria", "monto"]
        if invoices
        else ["name", "category", "amount"]
    )
    entries = []
    seen = set()
    try:
        with Path(path).open(encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh, strict=True)
            if reader.fieldnames is None:
                raise DataError("el archivo no tiene encabezado")
            headers = [name.strip() for name in reader.fieldnames]
            if any(not name for name in headers) or len(headers) != len(set(headers)):
                raise DataError("hay nombres de columna vacíos o repetidos")
            missing = [name for name in required if name not in headers]
            if missing:
                raise DataError("faltan columnas: " + ", ".join(missing))
            reader.fieldnames = headers
            for raw in reader:
                try:
                    if None in raw or any(value is None for value in raw.values()):
                        raise DataError("la cantidad de campos no coincide con el encabezado")
                    row = {key: value.strip() for key, value in raw.items()}
                    empty = [key for key in required if not row[key]]
                    if empty:
                        raise DataError("faltan valores en: " + ", ".join(empty))
                    if invoices:
                        value = cents(row["monto"], positive=True)
                        parsed = date.fromisoformat(row["fecha"])
                        if parsed.isoformat() != row["fecha"]:
                            raise DataError("la fecha debe tener el formato AAAA-MM-DD")
                        key = (row["proveedor"].casefold(), row["numero"].casefold())
                        if key in seen:
                            raise DataError("factura repetida para el mismo proveedor")
                        seen.add(key)
                        entry = Entry(
                            row["proveedor"] + " / " + row["numero"],
                            row["categoria"],
                            value,
                            row["proveedor"],
                            row["fecha"][:7],
                        )
                    else:
                        entry = Entry(row["name"], row["category"], cents(row["amount"]))
                    entries.append(entry)
                except DataError as exc:
                    raise DataError(f"línea {reader.line_num}: {exc}") from exc
                except ValueError as exc:
                    raise DataError(
                        f"línea {reader.line_num}: fecha inexistente o con formato incorrecto"
                    ) from exc
    except csv.Error as exc:
        raise DataError(f"línea {reader.line_num}: CSV mal formado: {exc}") from exc
    except UnicodeError as exc:
        raise DataError("el archivo debe estar guardado en UTF-8") from exc
    return entries


def build_db(rows: list[Entry]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(
            "CREATE TABLE items (name TEXT NOT NULL, category TEXT NOT NULL, "
            "amount_cents INTEGER NOT NULL, supplier TEXT NOT NULL, month TEXT NOT NULL)"
        )
        conn.executemany(
            "INSERT INTO items(name, category, amount_cents, supplier, month) "
            "VALUES (?, ?, ?, ?, ?)",
            [(r.name, r.category, r.amount_cents, r.supplier, r.month) for r in rows],
        )
        conn.commit()
    except Exception:
        conn.close()
        raise
    return conn


def money(value: int) -> str:
    sign = "-" if value < 0 else ""
    whole, fraction = divmod(abs(value), 100)
    return f"{sign}{whole}.{fraction:02d}"


def category_totals(conn: sqlite3.Connection) -> list[tuple[str, int]]:
    return conn.execute(
        "SELECT category, SUM(amount_cents) FROM items GROUP BY category ORDER BY category"
    ).fetchall()


GROUPS = {
    # columna: orden del reporte HTML
    "category": "SUM(amount_cents) DESC, category",
    "supplier": "SUM(amount_cents) DESC, supplier",
    "month": "month",
}


def grouped_totals(conn: sqlite3.Connection, column: str) -> list[tuple[str, int, int]]:
    """Total y cantidad de filas por columna. Solo acepta las columnas de GROUPS."""
    order = GROUPS[column]
    return conn.execute(
        f"SELECT {column}, SUM(amount_cents), COUNT(*) FROM items "
        f"GROUP BY {column} ORDER BY {order}"
    ).fetchall()


def summarize(conn: sqlite3.Connection) -> str:
    total = conn.execute("SELECT COALESCE(SUM(amount_cents), 0) FROM items").fetchone()[0]
    lines = [f"total={money(total)}"]
    lines.extend(f"{category}={money(amount)}" for category, amount in category_totals(conn))
    return "\n".join(lines)


def csv_safe(value: str) -> str:
    if value.startswith(("\t", "\r", "\n")) or value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def write_new(destination: Path, text: str, encoding: str = "utf-8") -> None:
    """Crear un archivo nuevo; si falla a mitad de camino, no deja restos."""
    destination = Path(destination)
    with destination.open("x", encoding=encoding, newline="") as fh:
        try:
            fh.write(text)
        except BaseException:
            fh.close()
            destination.unlink(missing_ok=True)
            raise


def export_summary(conn: sqlite3.Connection, destination: Path) -> None:
    """Crear el reporte sin sobrescribir archivos existentes."""
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["categoria", "total"])
    for category, amount in category_totals(conn):
        writer.writerow([csv_safe(category), money(amount)])
    write_new(destination, output.getvalue(), encoding="utf-8-sig")


def month_label(value: str) -> str:
    year, month = value.split("-")
    return f"{MONTHS[int(month) - 1]} {year}"


def html_table(title: str, rows: list[tuple[str, int, int]], total: int) -> str:
    peak = max((abs(amount) for _, amount, _ in rows), default=0) or 1
    body = []
    for label, amount, count in rows:
        width = round(abs(amount) * 100 / peak)
        share = f"{amount * 100 / total:.1f} %" if total > 0 and amount >= 0 else ""
        css = ' class="neg"' if amount < 0 else ""
        body.append(
            f'<tr{css}><th scope="row">{html.escape(label)}'
            f'<span class="bar"><i style="width:{width}%"></i></span></th>'
            f"<td>{count}</td><td>{money(amount)}</td><td>{share}</td></tr>"
        )
    return (
        f"<section><h2>{html.escape(title)}</h2><table>"
        '<thead><tr><th scope="col"></th><th scope="col">Filas</th>'
        '<th scope="col">Total</th><th scope="col">%</th></tr></thead>'
        f"<tbody>{''.join(body)}</tbody></table></section>"
    )


HTML_STYLE = """
:root{color-scheme:light;--ink:#1f2a24;--muted:#66736b;--line:#e3e8e2;--bar:#7fae94}
*{box-sizing:border-box}
body{margin:0;background:#f5f7f4;color:var(--ink);font:16px/1.5 system-ui,sans-serif}
main{max-width:760px;margin:0 auto;padding:32px 16px 48px}
h1{margin:0 0 4px;font-size:1.7rem}
.fuente{margin:0 0 24px;color:var(--muted);font-size:.9rem;overflow-wrap:anywhere}
.cifras{display:grid;grid-template-columns:repeat(auto-fit,minmax(105px,1fr));gap:10px}
.cifras div{background:#fff;border:1px solid var(--line);border-radius:12px;padding:14px 16px}
.cifras dt{color:var(--muted);font-size:.85rem}
.cifras dd{margin:0;font-size:1.4rem;font-weight:700}
section{background:#fff;border:1px solid var(--line);border-radius:12px;padding:16px;margin-top:16px}
h2{margin:0 0 8px;font-size:1.1rem}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
th,td{padding:8px 4px;border-top:1px solid var(--line);text-align:right;white-space:nowrap}
thead th{border-top:0;color:var(--muted);font-size:.8rem;font-weight:600}
tbody th{text-align:left;font-weight:600;white-space:normal;overflow-wrap:anywhere;width:55%}
.bar{display:block;height:6px;margin-top:6px;background:#edf1ec;border-radius:3px}
.bar i{display:block;height:100%;background:var(--bar);border-radius:3px}
.neg .bar i{background:#d99a8b}
footer{margin-top:24px;color:var(--muted);font-size:.8rem}
@media (max-width:480px){td:last-child,thead th:last-child{display:none}}
"""


def html_report(conn: sqlite3.Connection, source: str, *, invoices: bool = False) -> str:
    """Reporte en un solo archivo HTML, sin recursos externos."""
    total, count = conn.execute(
        "SELECT COALESCE(SUM(amount_cents), 0), COUNT(*) FROM items"
    ).fetchone()
    title = "Resumen de facturas" if invoices else "Resumen por categoría"
    figures = [("Total", money(total)), ("Filas", str(count))]
    sections = [html_table("Por categoría", grouped_totals(conn, "category"), total)]
    if invoices:
        suppliers = grouped_totals(conn, "supplier")
        months = [(month_label(m), a, c) for m, a, c in grouped_totals(conn, "month")]
        figures.append(("Proveedores", str(len(suppliers))))
        sections.append(html_table("Por proveedor", suppliers, total))
        sections.append(html_table("Por mes", months, total))
    cards = "".join(f"<div><dt>{name}</dt><dd>{value}</dd></div>" for name, value in figures)
    return (
        '<!doctype html>\n<html lang="es"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{title}</title><style>{HTML_STYLE}</style></head><body><main>"
        f'<h1>{title}</h1><p class="fuente">Archivo: {html.escape(source)}</p>'
        f'<dl class="cifras">{cards}</dl>{"".join(sections)}'
        "<footer>Generado con reportes-csv. Los importes se suman en centavos exactos.</footer>"
        "</main></body></html>\n"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Lee un CSV y muestra el total por categoría.")
    parser.add_argument("--data", type=Path, default=DATA, metavar="ARCHIVO", help="CSV de entrada")
    parser.add_argument(
        "--facturas",
        action="store_true",
        help="usar las columnas numero, proveedor, fecha, categoria y monto",
    )
    parser.add_argument(
        "--salida", type=Path, metavar="ARCHIVO", help="guardar el resumen en un CSV nuevo"
    )
    parser.add_argument(
        "--html", type=Path, metavar="ARCHIVO", help="guardar un reporte HTML nuevo"
    )
    args = parser.parse_args(argv)
    outputs = [path for path in (args.salida, args.html) if path is not None]
    if len(outputs) == 2 and outputs[0].resolve() == outputs[1].resolve():
        print("Error: --salida y --html tienen que ser archivos distintos.", file=sys.stderr)
        return 1
    try:
        if any(path.exists() for path in outputs):
            raise FileExistsError
        entries = load_rows(args.data, invoices=args.facturas)
        with closing(build_db(entries)) as conn:
            report = summarize(conn)
            if args.salida is not None:
                export_summary(conn, args.salida)
            if args.html is not None:
                page = html_report(conn, args.data.name, invoices=args.facturas)
                write_new(args.html, page)
    except FileNotFoundError as exc:
        print(f"Error: no existe el archivo o la carpeta: {exc.filename}", file=sys.stderr)
        return 1
    except FileExistsError:
        print("Error: el archivo de salida ya existe. Elegí otro nombre.", file=sys.stderr)
        return 1
    except (DataError, OSError, sqlite3.Error) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
