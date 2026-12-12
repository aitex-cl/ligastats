"""Ranking de equipos por tarjetas en la temporada en curso.

Puntos de tarjetas = amarillas + PESO_ROJA × rojas (roja = 2, igual que la casa). Para cada equipo:
tarjetas del partido, propias y del rival por partido. Clase por liga según tarjetas totales por
partido: tercio alto = caliente, tercio bajo = limpio, el resto = normal.

Se recalcula en la tarea "diario" y lo usan las señales publicadas para clasificar los partidos.
"""
from __future__ import annotations

from datetime import date

from . import config, db

ESQUEMA = """
CREATE TABLE IF NOT EXISTS ranking_tarjetas (
    liga TEXT NOT NULL,
    temporada TEXT NOT NULL,
    equipo TEXT NOT NULL,
    posicion INTEGER NOT NULL,
    clase TEXT NOT NULL,               -- caliente | normal | limpio
    pj INTEGER NOT NULL,
    total_pp REAL NOT NULL,            -- tarjetas del partido por partido
    propias_pp REAL NOT NULL,
    rival_pp REAL NOT NULL,
    pct_5_mas REAL NOT NULL,           -- partidos con 5 o más tarjetas
    actualizado TEXT NOT NULL,
    PRIMARY KEY (liga, temporada, equipo)
);
"""


def _puntos(amarillas, rojas) -> float:
    return (amarillas or 0) + config.PESO_ROJA * (rojas or 0)


def calcular(hoy: date | None = None) -> dict:
    """Recalcula el ranking de la temporada en curso. Devuelve cuántos equipos por liga y clase."""
    temporada = config.temporada_actual(hoy)
    eq: dict[tuple, dict] = {}
    with db.conexion() as con:
        for p in con.execute("SELECT liga, local, visita, al, av, rl, rv FROM partidos "
                             "WHERE temporada = ? AND al IS NOT NULL AND av IS NOT NULL", (temporada,)):
            tl, tv = _puntos(p["al"], p["rl"]), _puntos(p["av"], p["rv"])
            for equipo, propias, rival in ((p["local"], tl, tv), (p["visita"], tv, tl)):
                e = eq.setdefault((p["liga"], equipo), {"pj": 0, "propias": 0.0, "rival": 0.0, "cinco": 0})
                e["pj"] += 1
                e["propias"] += propias
                e["rival"] += rival
                e["cinco"] += (tl + tv) >= 5
        por_liga: dict[str, list] = {}
        for (liga, equipo), e in eq.items():
            por_liga.setdefault(liga, []).append({
                "equipo": equipo, "pj": e["pj"], "propias_pp": e["propias"] / e["pj"],
                "rival_pp": e["rival"] / e["pj"], "total_pp": (e["propias"] + e["rival"]) / e["pj"],
                "pct_5_mas": e["cinco"] / e["pj"]})
        con.execute("DELETE FROM ranking_tarjetas WHERE temporada = ?", (temporada,))
        resumen = {"temporada": temporada, "ligas": {}}
        ahora = db.ahora()
        for liga, lista in por_liga.items():
            lista.sort(key=lambda x: (-x["total_pp"], -x["propias_pp"], x["equipo"]))
            n = len(lista)
            tercio = round(n / 3)
            for i, x in enumerate(lista):
                clase = "caliente" if i < tercio else ("limpio" if i >= n - tercio else "normal")
                con.execute(
                    "INSERT INTO ranking_tarjetas (liga, temporada, equipo, posicion, clase, pj, total_pp, propias_pp, "
                    "rival_pp, pct_5_mas, actualizado) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (liga, temporada, x["equipo"], i + 1, clase, x["pj"], round(x["total_pp"], 3),
                     round(x["propias_pp"], 3), round(x["rival_pp"], 3), round(x["pct_5_mas"], 3), ahora))
            resumen["ligas"][liga] = {"equipos": n, "caliente": tercio, "limpio": tercio, "normal": n - 2 * tercio}
    return resumen


def tabla(liga: str | None = None, hoy: date | None = None, temporada: str | None = None) -> list[dict]:
    temporada = temporada or config.temporada_actual(hoy)
    sql, args = "SELECT * FROM ranking_tarjetas WHERE temporada = ?", [temporada]
    if liga:
        sql += " AND liga = ?"; args.append(liga)
    with db.conexion() as con:
        return [dict(r) for r in con.execute(sql + " ORDER BY liga, posicion", args)]


def clases(con, liga: str, equipos: tuple[str, ...], fecha: str) -> dict[str, str | None]:
    """Clase de cada equipo en la temporada del partido (None si el equipo no está en el ranking)."""
    temporada = config.temporada_actual(date.fromisoformat(fecha))
    q = ",".join("?" * len(equipos))
    filas = {r["equipo"]: r["clase"] for r in con.execute(
        f"SELECT equipo, clase FROM ranking_tarjetas WHERE liga = ? AND temporada = ? AND equipo IN ({q})",
        (liga, temporada, *equipos))}
    return {e: filas.get(e) for e in equipos}
