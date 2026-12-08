# Databricks notebook source
# MAGIC %md
# MAGIC # Auditrail · pruebas en Databricks
# MAGIC
# MAGIC Este notebook comprueba, paso a paso, si Auditrail puede correr en este workspace **sin la interfaz de Streamlit**.
# MAGIC Cada paso registra su resultado (OK / FALLA / OMITIDO) y al final hay un resumen.
# MAGIC
# MAGIC | Paso | Qué prueba | Necesita internet | Necesita API key |
# MAGIC |---|---|---|---|
# MAGIC | 1 | Instalar dependencias (PyPI) | PyPI | No |
# MAGIC | 2 | Encontrar el código e importarlo | No | No |
# MAGIC | 3 | Pruebas unitarias offline (`tests/`) | No | No |
# MAGIC | 4 | Conectividad a cada dominio que usa la app | Sí | No |
# MAGIC | 5 | Cargar las claves desde un secret scope | No | — |
# MAGIC | 6 | Cada fuente por separado: BCRP, Google News, OpenAI, búsqueda web | Sí | Parcial |
# MAGIC | 7 | Pipeline completo: detectar sector → recolectar → RAG → informe | Sí | Sí |
# MAGIC | 8 | PDF (reportlab, porque aquí no hay LaTeX) | No | No |
# MAGIC
# MAGIC **Requisito:** el repo debe estar en el workspace como *Git folder* (Workspace → Create → Git folder →
# MAGIC `https://github.com/henryluis0603/contexta`). Este notebook está en `databricks/` y encuentra solo la raíz del repo.
# MAGIC
# MAGIC **Datos:** los pasos 6 y 7 envían el nombre de la empresa a OpenAI. Usa empresas públicas (las de la lista demo),
# MAGIC no información interna de clientes del banco.

# COMMAND ----------

# MAGIC %md ## Paso 1 · Instalar dependencias
# MAGIC Solo lo que necesita el pipeline (sin `streamlit` ni `fastmcp`). Si falla, el workspace no tiene salida a PyPI:
# MAGIC pide al área de plataforma un mirror interno o que agreguen las librerías al cluster.

# COMMAND ----------

import subprocess
import sys

PAQUETES = ["openai>=1.60", "pydantic>=2.7", "httpx", "feedparser", "trafilatura", "googlenewsdecoder",
            "python-dotenv", "reportlab", "scikit-learn", "pytest"]
r = subprocess.run([sys.executable, "-m", "pip", "install", "-q", *PAQUETES], capture_output=True, text=True)
print("OK: dependencias instaladas" if r.returncode == 0 else "FALLA al instalar:\n" + r.stdout[-3000:] + r.stderr[-3000:])

# COMMAND ----------

# Reinicia Python para que tome las versiones recién instaladas (borra todas las variables anteriores).
dbutils.library.restartPython()

# COMMAND ----------

# MAGIC %md ## Parámetros
# MAGIC Se muestran arriba del notebook como widgets. El secret scope es opcional: sin él, los pasos que usan OpenAI se omiten.

# COMMAND ----------

dbutils.widgets.text("empresa", "Cementos Pacasmayo", "Empresa")
dbutils.widgets.text("sector", "", "Sector (vacío = detectar)")
dbutils.widgets.text("subsector", "", "Subsector (vacío = detectar)")
dbutils.widgets.text("dias", "120", "Días de noticias")
dbutils.widgets.text("secret_scope", "auditrail", "Secret scope")
dbutils.widgets.text("modelo", "gpt-4.1-mini", "Modelo OpenAI")
dbutils.widgets.text("ruta_repo", "", "Ruta del repo (vacío = automática)")

# COMMAND ----------

# Registro de resultados y utilidades comunes a todos los pasos.
import os
import time
import traceback

RESULTADOS: list[dict] = []


def registrar(paso: str, estado: str, detalle: str = "", segundos: float | None = None):
    RESULTADOS.append({"paso": paso, "estado": estado, "detalle": detalle[:500],
                       "segundos": None if segundos is None else round(segundos, 1)})
    icono = {"OK": "✅", "FALLA": "❌", "OMITIDO": "⏭️", "AVISO": "⚠️"}.get(estado, "•")
    print(f"{icono} [{estado}] {paso}" + (f" — {detalle}" if detalle else "")
          + (f" ({segundos:.1f} s)" if segundos is not None else ""))


def probar(paso: str, fn, *args, **kwargs):
    """Ejecuta fn y registra OK o FALLA sin detener el notebook. Devuelve el resultado o None."""
    t0 = time.time()
    try:
        out = fn(*args, **kwargs)
        registrar(paso, "OK", segundos=time.time() - t0)
        return out
    except Exception as ex:
        registrar(paso, "FALLA", f"{type(ex).__name__}: {ex}", time.time() - t0)
        traceback.print_exc(limit=3)
        return None

# COMMAND ----------

# MAGIC %md ## Paso 2 · Encontrar el código e importarlo

# COMMAND ----------

from pathlib import Path

sys.dont_write_bytecode = True  # no llenar el Git folder de __pycache__


def encontrar_raiz() -> Path:
    if dbutils.widgets.get("ruta_repo").strip():
        return Path(dbutils.widgets.get("ruta_repo").strip())
    for p in [Path.cwd(), *Path.cwd().parents]:
        if (p / "ai" / "rag.py").exists() and (p / "backend").exists():
            return p
    raise FileNotFoundError("No encontré el repo. Escribe su ruta en el widget 'ruta_repo' "
                            "(p. ej. /Workspace/Users/<tu_usuario>/contexta).")


RAIZ = probar("Encontrar la raíz del repo", encontrar_raiz)
if RAIZ:
    sys.path.insert(0, str(RAIZ))
    os.chdir(RAIZ)
    print("Raíz:", RAIZ, "| Python", sys.version.split()[0])

# COMMAND ----------

# MAGIC %md ## Paso 3 · Pruebas unitarias offline
# MAGIC Corre `tests/test_rag.py`: fragmentación, recuperación, validación de citas y filtros de fuentes. No usa internet ni API key.

# COMMAND ----------

import pytest

t0 = time.time()
codigo = pytest.main([str(RAIZ / "tests"), "-q", "-p", "no:cacheprovider", "--no-header"])
registrar("Pruebas unitarias offline (pytest)", "OK" if codigo == 0 else "FALLA",
          f"código de salida {int(codigo)}", time.time() - t0)

# COMMAND ----------

# MAGIC %md ## Paso 4 · Conectividad
# MAGIC Prueba cada dominio que usa la app. Si los de OpenAI o Google News fallan, la app no puede correr en este workspace
# MAGIC sin que plataforma abra la salida (egress) a esos dominios.

# COMMAND ----------

import httpx
import pandas as pd

UA = {"User-Agent": "Mozilla/5.0 (Auditrail; research bot)"}
DESTINOS = {
    "OpenAI (modelo y embeddings)": ("https://api.openai.com/v1/models", True),
    "Google News RSS": ("https://news.google.com/rss/search?q=BCRP&hl=es-419&gl=PE&ceid=PE:es-419", True),
    "API del BCRP": ("https://estadisticas.bcrp.gob.pe/estadisticas/series/api/PN01728AM/json/2025-1/2025-3", True),
    "Tavily (opcional)": ("https://api.tavily.com", False),
    "Gestión": ("https://gestion.pe", False),
    "El Comercio": ("https://elcomercio.pe", False),
    "Andina": ("https://andina.pe", False),
    "SMV": ("https://www.smv.gob.pe", False),
    "gob.pe": ("https://www.gob.pe", False),
}
print("Proxy en el entorno:", {k: v for k, v in os.environ.items() if "proxy" in k.lower()} or "ninguno")

filas = []
for nombre, (url, critico) in DESTINOS.items():
    t0 = time.time()
    try:
        r = httpx.get(url, headers=UA, timeout=15, follow_redirects=True)
        # 401 de OpenAI sin clave = hay conexión. Cualquier respuesta HTTP prueba que se llega al servidor.
        ok, det = True, f"HTTP {r.status_code}"
    except Exception as ex:
        ok, det = False, f"{type(ex).__name__}: {str(ex)[:120]}"
    filas.append({"destino": nombre, "url": url, "crítico": critico, "conecta": ok, "detalle": det,
                  "segundos": round(time.time() - t0, 1)})
    registrar(f"Conectividad · {nombre}", "OK" if ok else ("FALLA" if critico else "AVISO"), det, time.time() - t0)

display(pd.DataFrame(filas))

# COMMAND ----------

# MAGIC %md ## Paso 5 · Claves
# MAGIC Se leen de un **secret scope** (nunca las escribas en el notebook). Claves esperadas en el scope:
# MAGIC `OPENAI_API_KEY` (obligatoria para los pasos 6 y 7) y `TAVILY_API_KEY` (opcional).
# MAGIC Para crearlas: `databricks secrets create-scope auditrail` y `databricks secrets put-secret auditrail OPENAI_API_KEY`.
# MAGIC Si no tienes permiso para crear scopes, pídeselo al administrador del workspace.

# COMMAND ----------

scope = dbutils.widgets.get("secret_scope").strip()
for clave in ("OPENAI_API_KEY", "TAVILY_API_KEY"):
    try:
        os.environ[clave] = dbutils.secrets.get(scope, clave)
        registrar(f"Secret {clave}", "OK", f"leído del scope '{scope}'")
    except Exception as ex:
        estado = "FALLA" if clave == "OPENAI_API_KEY" else "OMITIDO"
        registrar(f"Secret {clave}", estado, f"no disponible en el scope '{scope}' ({type(ex).__name__})")

# Variables que el código lee al importarse: van antes de importar ai/ y backend/.
os.environ["OPENAI_MODEL"] = dbutils.widgets.get("modelo").strip() or "gpt-4.1-mini"
os.environ.setdefault("OPENAI_EMBED_MODEL", "text-embedding-3-small")
os.environ.setdefault("PRICE_INPUT_PER_1M", "0.40")   # gpt-4.1-mini, ver .env.example
os.environ.setdefault("PRICE_OUTPUT_PER_1M", "1.60")
os.environ.setdefault("PRICE_EMBED_PER_1M", "0.02")
HAY_OPENAI = bool(os.getenv("OPENAI_API_KEY"))

# COMMAND ----------

from ai.detectar_sector import detectar_sector
from ai.rag import analizar
from backend.recolector import recolectar
from backend.reporte_pdf import generar_pdf, motor_disponible
from backend.sources.bcrp import SUBSECTORES, serie
from backend.sources.noticias import buscar_rss
from backend.sources.web import buscar_web, proveedor

registrar("Importar los módulos de Auditrail", "OK")

# COMMAND ----------

# MAGIC %md ## Paso 6 · Cada fuente por separado

# COMMAND ----------

empresa = dbutils.widgets.get("empresa").strip()

s = probar("BCRP · serie del PBI (PN01728AM)", serie, "PN01728AM")
if s:
    print(f"   {len(s.get('datos', []))} observaciones; última: {s['datos'][-1] if s.get('datos') else '—'}")

titulares = probar("Google News · titulares de la empresa", buscar_rss, f'"{empresa}" Perú', 365, 5)
if titulares is not None:
    print(f"   {len(titulares)} titulares")
    for t in titulares[:5]:
        print("   -", t["titulo"], "·", t["medio"], "·", t["fecha"])

if HAY_OPENAI:
    from openai import OpenAI

    def ping_openai():
        cli = OpenAI()
        r = cli.chat.completions.create(model=os.environ["OPENAI_MODEL"], max_tokens=5,
                                        messages=[{"role": "user", "content": "Responde solo: ok"}])
        e = cli.embeddings.create(model=os.environ["OPENAI_EMBED_MODEL"], input="prueba")
        return r.choices[0].message.content, len(e.data[0].embedding)

    out = probar("OpenAI · chat y embeddings", ping_openai)
    if out:
        print(f"   respuesta: {out[0]!r} · dimensión del embedding: {out[1]}")
    print("   Proveedor de búsqueda web:", proveedor())
    web = probar("Búsqueda web · ficha de la empresa", buscar_web, f'"{empresa}" RUC Perú actividad económica')
    if web is not None:
        print(f"   {len(web)} resultados")
        for w in web[:5]:
            print("   -", w["titulo"], "·", w["dominio"])
else:
    registrar("OpenAI · chat y embeddings", "OMITIDO", "sin OPENAI_API_KEY")
    registrar("Búsqueda web · ficha de la empresa", "OMITIDO", "sin OPENAI_API_KEY ni TAVILY_API_KEY")

# COMMAND ----------

# MAGIC %md ## Paso 7 · Pipeline completo
# MAGIC Igual que el botón *Analizar contexto* de la app, pero siempre en vivo (sin caché). Toma alrededor de 1 a 2 minutos.
# MAGIC Sin API key corre en modo offline: recolecta la evidencia y la recupera con TF-IDF, pero no redacta el informe.

# COMMAND ----------

sector = dbutils.widgets.get("sector").strip()
subsector = dbutils.widgets.get("subsector").strip() or None
dias = int(dbutils.widgets.get("dias") or 120)

if not sector:
    det = probar("Detectar sector y subsector", detectar_sector, empresa) if HAY_OPENAI else None
    if det:
        sector, subsector = det["sector"], det["subsector"]
        print(f"   {sector} › {subsector} (confianza {det['confianza']}) · {det['actividad']}")
    else:
        sector = next(iter(SUBSECTORES))
        registrar("Detectar sector y subsector", "AVISO", f"no se pudo detectar; uso '{sector}'. Llena el widget.")

datos = probar("Recolectar evidencia (noticias, BCRP, web)", recolectar, empresa, sector,
               usar_cache=False, dias=dias, subsector=subsector)
res = None
if datos:
    docs = datos["documentos"]
    print(f"   {len(docs)} documentos · {len(datos['series'])} series del BCRP")
    display(pd.DataFrame([{"dimensión": d.dimension, "tipo": d.tipo, "fuente": d.fuente, "fecha": d.fecha,
                           "título": d.titulo, "url": d.url} for d in docs]))
    res = probar("RAG e informe con citas", analizar, empresa,
                 " › ".join(x for x in (sector, subsector) if x), docs, datos["fecha"])

# COMMAND ----------

# Resumen del informe generado
if res and res.get("informe"):
    inf = res["informe"]
    u = res["uso"]
    print("RESUMEN EJECUTIVO\n", inf.resumen_ejecutivo, "\n")
    print("FICHA")
    for d in inf.ficha_empresa:
        print(f"  {d.campo}: {d.valor} {d.fuentes}")
    print("\nSEÑAL POR DIMENSIÓN")
    for d in inf.dimensiones:
        print(f"  {d.nombre}: {d.senal} ({len(d.hallazgos)} hallazgos)")
    print(f"\nAlertas: {len(inf.senales_y_alertas)} · grupo económico: {inf.grupo_economico.pertenece}")
    print(f"Afirmaciones descartadas por cita inválida: {res['descartados']}")
    print(f"Tokens: entrada {u['input_tokens']:,} · salida {u['output_tokens']:,} · embeddings "
          f"{u['embedding_tokens']:,} · costo ≈ US$ {u.get('costo_usd')}")
    registrar("Informe con contenido", "OK" if inf.dimensiones else "AVISO",
              f"{len(inf.dimensiones)} dimensiones, {len(res['etiquetas'])} fuentes citables")
elif res:
    print("Modo offline: sin informe. Evidencia recuperada por dimensión:")
    for dim, lista in res["recuperados"].items():
        print(f"  {dim}: {len(lista)} fragmentos")

# COMMAND ----------

# MAGIC %md ## Paso 8 · PDF
# MAGIC Aquí no hay LaTeX, así que debería usar reportlab. Se guarda en tu carpeta del workspace y deja un enlace de descarga.

# COMMAND ----------

import base64

print("Motor de LaTeX:", motor_disponible() or "ninguno (se usará reportlab)")
if res and res.get("informe"):
    out = probar("Generar PDF", generar_pdf, datos, res)
    if out:
        pdf, nota = out
        print("  ", nota, f"· {len(pdf) / 1024:.0f} KB")
        usuario = spark.sql("select current_user()").first()[0]
        destino = Path(f"/Workspace/Users/{usuario}/auditrail_pruebas")
        nombre = f"contexto_{empresa.replace(' ', '_')}.pdf"
        try:
            destino.mkdir(parents=True, exist_ok=True)
            (destino / nombre).write_bytes(pdf)
            print("   Guardado en", destino / nombre)
        except Exception as ex:
            registrar("Guardar PDF en el workspace", "AVISO", f"{type(ex).__name__}: {ex}")
        displayHTML(f'<a download="{nombre}" href="data:application/pdf;base64,'
                    f'{base64.b64encode(pdf).decode()}">📄 Descargar {nombre}</a>')
else:
    registrar("Generar PDF", "OMITIDO", "no hay informe (falta API key o falló el paso 7)")

# COMMAND ----------

# MAGIC %md ## Resumen

# COMMAND ----------

resumen = pd.DataFrame(RESULTADOS)
display(resumen)
fallas = resumen[resumen.estado == "FALLA"]
if fallas.empty:
    print("✅ Sin fallas: Auditrail puede correr en este workspace.")
else:
    print(f"❌ {len(fallas)} falla(s). Revisa la columna 'detalle': casi siempre es salida a internet bloqueada "
          "o un secret que falta.")
