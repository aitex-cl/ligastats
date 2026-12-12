"""Señales publicadas por jornada: tarjetas "menos 4.5" (partidos tranquilos) y "más 2.5 / 3.5"
(partidos calientes).

Cada señal se registra antes del partido con la cuota de la casa, queda congelada (como las
proyecciones) y se liquida sola con el resultado de su proyección. Jornada = sábado del fin de
semana (los partidos de martes a viernes cuentan para el sábado siguiente).

Reglas (v12-dic):
- cuota ≥ SENAL_CUOTA_MIN y prob. modelo × cuota ≥ 1 + SENAL_VE_MIN
- menos 4.5: "dudosa" si prob. modelo < SENAL_PROB_MIN, derbi o algún equipo caliente
- más 2.5 / 3.5: al menos un equipo caliente o derbi, y prob. modelo ≥ SENAL_PROB_MIN
- tarjeta roja = 2
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import config, db, ranking
from .cuotas import _cuota

INDICADORES = {"menos45": ("under", 4.5), "mas25": ("over", 2.5), "mas35": ("over", 3.5)}
NOMBRE_INDICADOR = {"menos45": "Menos 4.5", "mas25": "Más 2.5", "mas35": "Más 3.5"}
GRUPOS = {
    "menos45_senal": "Menos 4.5 (solo señal)",
    "menos45_todas": "Menos 4.5 (incluye dudosas)",
    "mas": "Más 2.5 / 3.5",
}

ESQUEMA = """
CREATE TABLE IF NOT EXISTS senales_publicadas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    jornada TEXT NOT NULL,             -- sábado de la jornada (AAAA-MM-DD)
    creada_en TEXT NOT NULL,
    proyeccion_id INTEGER NOT NULL REFERENCES proyecciones(id),
    partido_id TEXT NOT NULL,
    liga TEXT NOT NULL,
    fecha TEXT NOT NULL,               -- fecha y hora del partido en hora del Reino Unido (como proyecciones)
    hora TEXT,
    local TEXT NOT NULL,
    visita TEXT NOT NULL,
    indicador TEXT NOT NULL CHECK (indicador IN ('menos45', 'mas25', 'mas35')),
    grupo TEXT NOT NULL CHECK (grupo IN ('menos', 'mas')),
    lado TEXT NOT NULL,
    linea REAL NOT NULL,
    casa TEXT NOT NULL,
    cuota REAL NOT NULL,
    cuota_contraria REAL,              -- cuota del otro lado (para quitar el margen)
    prob_modelo REAL NOT NULL,
    prob_casa_sin_margen REAL,
    valor_esperado REAL NOT NULL,      -- prob_modelo × cuota − 1
    clase TEXT,                        -- p. ej. 'limpio/normal', 'caliente/caliente derbi'
    tipo TEXT NOT NULL CHECK (tipo IN ('senal', 'dudosa')),
    motivo_dudosa TEXT,
    nota TEXT,
    estado TEXT NOT NULL DEFAULT 'pendiente',  -- pendiente | acertada | fallada | nula
    valor_real REAL,
    liquidado_en TEXT,
    UNIQUE (partido_id, grupo)
);
CREATE INDEX IF NOT EXISTS ix_pub_jornada ON senales_publicadas(jornada);

CREATE TRIGGER IF NOT EXISTS senales_publicadas_inmutables
BEFORE UPDATE OF jornada, creada_en, proyeccion_id, partido_id, liga, fecha, hora, local, visita, indicador,
    grupo, lado, linea, casa, cuota, cuota_contraria, prob_modelo, prob_casa_sin_margen, valor_esperado, clase,
    tipo, motivo_dudosa, nota ON senales_publicadas
BEGIN
    SELECT RAISE(ABORT, 'las señales publicadas no se pueden modificar');
END;

CREATE TRIGGER IF NOT EXISTS senales_publicadas_sin_borrar
BEFORE DELETE ON senales_publicadas
BEGIN
    SELECT RAISE(ABORT, 'las señales publicadas no se pueden borrar');
END;

CREATE TRIGGER IF NOT EXISTS senales_publicadas_liquidar_una_vez
BEFORE UPDATE OF estado ON senales_publicadas
WHEN OLD.estado <> 'pendiente'
BEGIN
    SELECT RAISE(ABORT, 'la señal ya estaba liquidada');
END;
"""


# ------------------------------------------------------------------ utilidades
def jornada_de(fecha: str) -> str:
    """Sábado de la jornada: sábado a lunes cuentan para ese sábado; martes a viernes, para el siguiente."""
    d = date.fromisoformat(fecha)
    desde_sabado = (d.weekday() - 5) % 7  # sáb 0, dom 1, lun 2, mar 3 … vie 6
    return (d - timedelta(days=desde_sabado) if desde_sabado <= 2
            else d + timedelta(days=7 - desde_sabado)).isoformat()


def inicio_partido(fecha: str, hora: str | None) -> datetime:
    """Hora de inicio (con zona). football-data publica la hora del Reino Unido."""
    try:
        h, m = (hora or "23:59").split(":")[:2]
        dt = datetime.fromisoformat(fecha).replace(hour=int(h), minute=int(m))
    except ValueError:
        dt = datetime.fromisoformat(fecha).replace(hour=23, minute=59)
    return dt.replace(tzinfo=ZoneInfo(config.ZONA_DATOS))


def url_jornada(jornada: str) -> str:
    return f"{config.WEB_URL.rstrip('/')}/jornada/{jornada}"


def _ganancia(s: dict) -> float:
    return {"acertada": s["cuota"] - 1, "fallada": -1.0}.get(s["estado"], 0.0)


# ------------------------------------------------------------------ registro
def registrar(proyeccion_id: int, indicador: str, cuota, casa: str | None = "Betano", tipo: str = "senal",
              clase: str | None = None, nota: str | None = None, derbi: bool = False, cuota_contraria=None,
              ahora: datetime | None = None) -> dict:
    """Registra una señal publicada. proyeccion_id puede ser cualquier proyección de tarjetas del partido:
    se usa la de la línea y lado del indicador. Si la misma señal ya estaba registrada, la devuelve
    sin duplicarla (la tarea del sábado puede reintentar)."""
    if indicador not in INDICADORES:
        raise ValueError(f"indicador no válido: use {', '.join(INDICADORES)}")
    if tipo not in ("senal", "dudosa"):
        raise ValueError("tipo no válido: use senal o dudosa")
    cuota = _cuota(cuota, "la señal")
    if cuota is None:
        raise ValueError("falta la cuota")
    contraria = _cuota(cuota_contraria, "el otro lado")
    casa = (casa or "Betano").strip() or "Betano"
    lado, linea = INDICADORES[indicador]
    grupo = "menos" if lado == "under" else "mas"
    ahora = ahora or datetime.now(timezone.utc)

    with db.conexion() as con:
        db.aplicar_parametros(con)
        base = con.execute("SELECT * FROM proyecciones WHERE id = ?", (int(proyeccion_id),)).fetchone()
        if not base:
            raise ValueError(f"no existe la proyección {proyeccion_id}")
        if base["mercado"] != "tarjetas":
            raise ValueError("las señales publicadas son solo de tarjetas")
        p = con.execute("SELECT * FROM proyecciones WHERE partido_id=? AND mercado='tarjetas' AND linea=? AND lado=? "
                        "AND version_modelo=?", (base["partido_id"], linea, lado, base["version_modelo"])).fetchone()
        if not p:
            raise ValueError(f"no hay proyección de {NOMBRE_INDICADOR[indicador].lower()} tarjetas para ese partido")
        ya = con.execute("SELECT * FROM senales_publicadas WHERE partido_id=? AND grupo=?",
                         (p["partido_id"], grupo)).fetchone()
        if ya:
            if ya["indicador"] != indicador:
                raise ValueError(f"ese partido ya tiene una señal de '{grupo}' ({ya['indicador']}, id {ya['id']})")
            return {"ok": True, "ya_registrada": True, "senal": dict(ya), "url": url_jornada(ya["jornada"])}
        if p["estado"] != "pendiente" or ahora >= inicio_partido(p["fecha"], p["hora"]):
            raise ValueError("el partido ya empezó: las señales se registran antes del inicio")
        hay_ranking = con.execute("SELECT 1 FROM ranking_tarjetas WHERE temporada=? LIMIT 1",
                                  (config.temporada_actual(date.fromisoformat(p["fecha"])),)).fetchone()
    if not hay_ranking:
        ranking.calcular(date.fromisoformat(p["fecha"]))

    with db.conexion() as con:
        cl = ranking.clases(con, p["liga"], (p["local"], p["visita"]), p["fecha"])
        if contraria is None:
            c = con.execute("SELECT cuota_menos, cuota_mas FROM cuotas_casa WHERE partido_id=? AND mercado='tarjetas' "
                            "AND linea=? ORDER BY id DESC LIMIT 1", (p["partido_id"], linea)).fetchone()
            if c:
                contraria = c["cuota_mas"] if lado == "under" else c["cuota_menos"]
        prob = float(p["prob"])
        ve = prob * cuota - 1
        prob_casa = None
        if contraria:
            prob_casa = (1 / cuota) / (1 / cuota + 1 / contraria)

        avisos = []
        if cuota < config.SENAL_CUOTA_MIN:
            raise ValueError(f"no cumple la regla: cuota {cuota:.2f} menor que {config.SENAL_CUOTA_MIN:.2f}")
        if ve < config.SENAL_VE_MIN - 1e-9:
            raise ValueError(f"no cumple la regla: prob. modelo × cuota = {prob * cuota:.3f}, "
                             f"se exige al menos {1 + config.SENAL_VE_MIN:.2f}")
        texto_clase = (clase or "").lower()
        es_derbi = bool(derbi) or "derbi" in texto_clase
        caliente = "caliente" in cl.values() or "caliente" in texto_clase
        if clase is None:
            clase = "/".join(cl[e] or "?" for e in (p["local"], p["visita"])) + (" derbi" if es_derbi else "")
        elif derbi and "derbi" not in texto_clase:
            clase += " derbi"

        motivo = None
        if grupo == "menos":
            motivos = []
            if prob < config.SENAL_PROB_MIN:
                motivos.append(f"modelo <{100 * config.SENAL_PROB_MIN:.0f} %")
            if es_derbi:
                motivos.append("derbi")
            if caliente:
                motivos.append("equipo caliente")
            if motivos:
                motivo = ", ".join(motivos)
                if tipo == "senal":
                    tipo = "dudosa"
                    avisos.append(f"se registró como dudosa: {motivo}")
            elif tipo == "dudosa":
                motivo = "marcada como dudosa al registrar"
        else:
            if not (caliente or es_derbi):
                raise ValueError("no cumple la regla de 'más': ningún equipo caliente ni derbi")
            if prob < config.SENAL_PROB_MIN:
                raise ValueError(f"no cumple la regla de 'más': prob. modelo {100 * prob:.0f} % "
                                 f"menor que {100 * config.SENAL_PROB_MIN:.0f} %")
            if tipo == "dudosa":
                motivo = "marcada como dudosa al registrar"
        if prob_casa is None:
            avisos.append("sin cuota del otro lado: no se calcula la prob. de la casa sin margen")

        jornada = jornada_de(p["fecha"])
        fila = {
            "jornada": jornada, "creada_en": db.ahora(), "proyeccion_id": p["id"], "partido_id": p["partido_id"],
            "liga": p["liga"], "fecha": p["fecha"], "hora": p["hora"], "local": p["local"], "visita": p["visita"],
            "indicador": indicador, "grupo": grupo, "lado": lado, "linea": linea, "casa": casa, "cuota": cuota,
            "cuota_contraria": contraria, "prob_modelo": round(prob, 4),
            "prob_casa_sin_margen": None if prob_casa is None else round(prob_casa, 4),
            "valor_esperado": round(ve, 4), "clase": clase, "tipo": tipo, "motivo_dudosa": motivo,
            "nota": nota,
        }
        sid = con.execute(f"INSERT INTO senales_publicadas ({','.join(fila)}) VALUES ({','.join('?' * len(fila))})",
                          list(fila.values())).lastrowid
        guardada = dict(con.execute("SELECT * FROM senales_publicadas WHERE id=?", (sid,)).fetchone())
    return {"ok": True, "senal": guardada, "avisos": avisos, "url": url_jornada(jornada)}


# ------------------------------------------------------------------ liquidación
def liquidar(con) -> int:
    """Copia el resultado de la proyección a cada señal pendiente cuya proyección ya se liquidó."""
    n = 0
    for s in con.execute(
            "SELECT s.id, p.estado, p.valor_real FROM senales_publicadas s JOIN proyecciones p ON p.id = s.proyeccion_id "
            "WHERE s.estado = 'pendiente' AND p.estado <> 'pendiente'").fetchall():
        con.execute("UPDATE senales_publicadas SET estado=?, valor_real=?, liquidado_en=? WHERE id=? "
                    "AND estado='pendiente'", (s["estado"], s["valor_real"], db.ahora(), s["id"]))
        n += 1
    return n


# ------------------------------------------------------------------ consulta
def resumen(filas: list[dict]) -> dict:
    """Por indicador: señales, aciertos, % sobre las decididas y unidades (1 u por señal)."""
    grupos = {
        "menos45_senal": [s for s in filas if s["indicador"] == "menos45" and s["tipo"] == "senal"],
        "menos45_todas": [s for s in filas if s["indicador"] == "menos45"],
        "mas": [s for s in filas if s["grupo"] == "mas"],
    }
    salida = {}
    for clave, g in grupos.items():
        dec = [s for s in g if s["estado"] in ("acertada", "fallada")]
        ac = sum(s["estado"] == "acertada" for s in dec)
        salida[clave] = {
            "indicador": GRUPOS[clave], "senales": len(g), "decididas": len(dec), "aciertos": ac,
            "pct": round(ac / len(dec), 3) if dec else None,
            "unidades": round(sum(_ganancia(s) for s in dec), 2),
            "pendientes": sum(s["estado"] == "pendiente" for s in g),
            "nulas": sum(s["estado"] == "nula" for s in g),
        }
    return salida


def _filas(sql: str, args=()) -> list[dict]:
    with db.conexion() as con:
        return [dict(r) for r in con.execute(sql, args)]


def jornadas() -> list[dict]:
    """Índice de jornadas con su resumen, de la más reciente a la más antigua."""
    todas = _filas("SELECT * FROM senales_publicadas ORDER BY jornada DESC")
    por = {}
    for s in todas:
        por.setdefault(s["jornada"], []).append(s)
    return [{"jornada": j, "senales": len(g), "resumen": resumen(g), "url": url_jornada(j)} for j, g in por.items()]


def jornada(fecha: str | None = None) -> dict:
    """Señales de una jornada (cualquier fecha sirve: se lleva a su sábado) con resultado, resumen y acumulado
    hasta esa jornada. Sin fecha: la última jornada con señales."""
    if fecha:
        j = jornada_de(fecha)
    else:
        ult = _filas("SELECT MAX(jornada) AS j FROM senales_publicadas")[0]["j"]
        if not ult:
            return {"jornada": None, "senales": [], "nota": "Aún no hay señales publicadas."}
        j = ult
    filas = _filas("SELECT * FROM senales_publicadas WHERE jornada = ? ORDER BY fecha, hora, liga, local", (j,))
    hasta = _filas("SELECT * FROM senales_publicadas WHERE jornada <= ?", (j,))
    for s in filas:
        s["ganancia"] = None if s["estado"] == "pendiente" else round(_ganancia(s), 2)
    return {"jornada": j, "partidos_desde": min((s["fecha"] for s in filas), default=None),
            "partidos_hasta": max((s["fecha"] for s in filas), default=None), "url": url_jornada(j), "senales": filas, "resumen": resumen(filas),
            "acumulado": {"jornadas": len({s["jornada"] for s in hasta}), **resumen(hasta)}}
