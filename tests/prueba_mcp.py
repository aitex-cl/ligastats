"""Levanta el MCP contra la base de prueba y llama sus herramientas con un cliente real."""
import asyncio
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

DATOS = Path(sys.argv[1]).resolve()

# partido futuro con proyecciones de tarjetas para probar las señales publicadas
import sqlite3  # noqa: E402
from datetime import date, timedelta  # noqa: E402

_con = sqlite3.connect(DATOS / "ligastats.db")
_futuro = (date.today() + timedelta(days=3)).isoformat()
_pid = f"E0|{_futuro}|Arsenal|Chelsea"
for linea, p_over in ((2.5, 0.80), (3.5, 0.66), (4.5, 0.50)):
    for lado, p in (("over", p_over), ("under", 1 - p_over)):
        _con.execute("INSERT INTO proyecciones (partido_id, liga, fecha, hora, local, visita, mercado, linea, lado, "
                     "media_esperada, prob, cuota_justa, cuota_minima, tipo, version_modelo, creado_en) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (_pid, "E0", _futuro, "15:00", "Arsenal", "Chelsea", "tarjetas", linea, lado, 4.4, p,
                      round(1 / p, 3), round(1.05 / p, 3), "proyeccion", "v1.1", "t"))
_con.commit()
ID_MENOS45 = _con.execute("SELECT id FROM proyecciones WHERE partido_id=? AND linea=4.5 AND lado='under'",
                          (_pid,)).fetchone()[0]
_con.close()
TOKEN = secrets.token_hex(32)
PUERTO = 8019
URL = f"http://127.0.0.1:{PUERTO}/mcp"
env = {**os.environ, "LIGASTATS_DATA": str(DATOS), "LIGASTATS_MCP_TOKEN": TOKEN,
       "LIGASTATS_MCP_PORT": str(PUERTO), "LIGASTATS_MCP_HOSTS": f"127.0.0.1:{PUERTO}",
       "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}
raiz = Path(__file__).resolve().parent.parent
srv = subprocess.Popen([sys.executable, "-m", "ligastats.mcp_server"], cwd=raiz, env=env,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
fallas = []


def chequear(cond, msg):
    print(("OK   " if cond else "FALLA"), msg)
    if not cond:
        fallas.append(msg)


async def main():
    for _ in range(30):
        try:
            if httpx.get(f"http://127.0.0.1:{PUERTO}/salud", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.5)
    chequear(httpx.post(URL, json={}, headers={"Authorization": "Bearer malo"}).status_code == 401,
             "rechaza clave incorrecta")
    async with streamablehttp_client(URL, headers={"Authorization": f"Bearer {TOKEN}"}) as (rd, wr, _):
        async with ClientSession(rd, wr) as s:
            await s.initialize()
            nombres = {t.name for t in (await s.list_tools()).tools}
            esperadas = {"estado_sistema", "senales_proximas", "proyeccion_partido", "rendimiento_modelo",
                         "registrar_apuesta", "ver_parametros", "ajustar_parametro", "ejecutar_actualizacion",
                         "registrar_senal", "senales_jornada", "ranking_tarjetas", "revisar_senales"}
            chequear(esperadas <= nombres, f"herramientas publicadas ({len(nombres)})")

            async def llamar(nombre, args=None):
                r = await s.call_tool(nombre, args or {})
                datos = [json.loads(c.text) for c in r.content]
                if isinstance(getattr(r, "structuredContent", None), dict) and "result" in r.structuredContent:
                    return r.isError, r.structuredContent["result"]
                return r.isError, (datos[0] if len(datos) == 1 else datos) if datos else None
            err, est = await llamar("estado_sistema")
            chequear(not err and est["parametros"]["CUOTA_PISO"] >= 1.2, "estado_sistema")
            err, r = await llamar("ajustar_parametro", {"nombre": "CUOTA_PISO", "valor": "9"})
            chequear(not err and "error" in r, "rechaza parámetro fuera de rango")
            err, r = await llamar("ajustar_parametro", {"nombre": "PROB_CANDIDATA", "valor": "0.56", "motivo": "ci"})
            chequear(not err and r.get("nuevo") == 0.56, "ajusta parámetro válido")
            err, r = await llamar("ver_parametros")
            chequear(not err and r["historial"][0]["motivo"] == "ci", "historial de parámetros")
            err, r = await llamar("proyeccion_partido", {"liga": "E0", "local": "Arsenal", "visita": "Chelsea"})
            chequear(not err and "tarjetas" in r, "proyeccion_partido")
            err, r = await llamar("rendimiento_modelo", {"mercado": "tarjetas"})
            chequear(not err and "proyecciones" in r, "rendimiento_modelo")
            # cuotas de la casa visibles en revisar_senales (corrección pendiente desde el 1-dic)
            err, r = await llamar("guardar_cuotas", {"proyeccion_id": ID_MENOS45, "cuota_menos": 1.9,
                                                     "cuota_mas": 1.85, "casa": "Betano"})
            chequear(not err and r.get("ok"), "guardar_cuotas")
            err, r = await llamar("revisar_senales", {"mercado": "tarjetas", "con_cuotas_casa": True, "limite": 10})
            fila = next((x for x in r if x["id"] == ID_MENOS45), None) if isinstance(r, list) else None
            chequear(not err and fila and fila["casa_cuota_menos"] == 1.9 and fila["casa_cuota_mas"] == 1.85
                     and fila["casa"] == "Betano", "revisar_senales devuelve casa_cuota_menos / casa_cuota_mas")
            err, r = await llamar("ranking_tarjetas", {"liga": "E0", "temporada": "2425"})
            chequear(not err and len(r["equipos"]) == 20, "ranking_tarjetas")
            # señales publicadas
            err, r = await llamar("registrar_senal", {"proyeccion_id": ID_MENOS45, "indicador": "mas35",
                                                      "cuota": 1.72, "derbi": True, "nota": "ci"})
            chequear(not err and r.get("ok") and r["senal"]["linea"] == 3.5 and r["senal"]["lado"] == "over"
                     and r["url"].startswith("https://stat.aitex.cl/jornada/"), "registrar_senal más 3.5")
            err, r = await llamar("registrar_senal", {"proyeccion_id": ID_MENOS45, "indicador": "menos45",
                                                      "cuota": 2.15})
            esperada = (1 / 2.15) / (1 / 2.15 + 1 / 1.85)
            chequear(not err and r.get("ok") and r["senal"]["tipo"] == "dudosa"
                     and abs(r["senal"]["prob_casa_sin_margen"] - esperada) < 0.001,
                     "registrar_senal menos 4.5 con modelo < 55 %: dudosa, prob. casa con la cuota guardada")
            err, r = await llamar("registrar_senal", {"proyeccion_id": ID_MENOS45, "indicador": "menos45",
                                                      "cuota": 1.3})
            chequear(not err and r.get("ya_registrada"), "registrar_senal repetida no duplica")
            err, r = await llamar("senales_jornada", {"jornada": _futuro})
            chequear(not err and len(r["senales"]) == 2 and r["resumen"]["mas"]["pendientes"] == 1,
                     "senales_jornada")
            err, r = await llamar("senales_jornada", {"jornada": "indice"})
            chequear(not err and len(r["jornadas"]) >= 1, "senales_jornada índice")


try:
    asyncio.run(main())
finally:
    srv.terminate()
    salida = srv.communicate(timeout=10)[0].decode(errors="replace")
if fallas:
    print(salida[-3000:])
print("RESULTADO MCP:", "TODO OK" if not fallas else f"{len(fallas)} FALLAS")
sys.exit(1 if fallas else 0)
