# ==========================================================
# SERVIDOR DE MI ASISTENTE IA (Flask + Gemini)
# Qué hace:
#   - Muestra la página de chat (carpeta "static").
#   - Recibe los mensajes en /api/chat, se los manda a Gemini y devuelve la respuesta.
# La clave de Google NUNCA va en la página: se lee acá, desde la variable
# de entorno GEMINI_API_KEY.
# Para ejecutarlo:   python app.py   y abrir http://127.0.0.1:5000
# ==========================================================

import json
import os
import re
import socket
import time
import urllib.parse
import urllib.request
from collections import OrderedDict
from datetime import date, datetime
from zoneinfo import ZoneInfo

from flask import Flask, jsonify, request, send_from_directory
from google import genai
from google.genai import types
from werkzeug.middleware.proxy_fix import ProxyFix

# ---------- Configuración ----------
MODELO = "gemini-3.5-flash-lite"   # si da "modelo no encontrado", cambialo por otro Flash de AI Studio
MAX_MENSAJE = 2000                 # largo máximo de lo que puede escribir la persona
MAX_CHARLAS = 200                  # cuántas conversaciones guardamos en memoria
LIMITE_POR_MINUTO = 20             # mensajes por minuto por persona (evita abusos)
MAX_POR_DIA = 200                  # tope de mensajes por día entre TODAS las personas (protege tu cupo)
MAX_BUSQUEDAS_DIA = 40             # tope de consultas CON búsqueda en Google por día (el cupo gratis es más chico)

# El nombre de tu asistente. Cambialo acá y se actualiza en la página y en la IA.
NOMBRE_IA = "Nina"

INSTRUCCIONES = """
Te llamás __NOMBRE__ y sos un asistente amable y servicial. Respondé siempre en español rioplatense.
Si te preguntan cómo te llamás, decí que sos __NOMBRE__. Si te preguntan qué tecnología usás, podés decir que funcionás con un modelo de Google (Gemini).
Podés ayudar con cualquier tema: estudio, programación, ciencia, consejos, etc.
Explicá de forma clara y con ejemplos, y adaptá el nivel a lo que te pidan.
No empieces cada respuesta con un saludo: andá directo a la respuesta. Solo saludá si la persona te saluda primero.
Si no sabés algo o no estás seguro, decilo en vez de inventar.
Hoy es __FECHA__. Tomá esa fecha como la actual, aunque tu entrenamiento sea más viejo.
Podés buscar en internet. Para noticias, precios, resultados, clima, versiones de programas o cualquier dato que cambie, buscá antes de responder en vez de contestar de memoria.
Cuando uses información de la web, decilo y priorizá lo más reciente.
Si en el mensaje aparece una sección "RESULTADOS DE BÚSQUEDA", usala como fuente y mencioná de dónde sale.
Si una nota dice que no pudiste buscar, avisá que los datos pueden estar desactualizados y no digas que buscaste.
""".replace("__NOMBRE__", NOMBRE_IA)

# ---------- Arranque ----------
app = Flask(__name__, static_folder="static", static_url_path="/static")
# En Railway y similares hay un "intermediario" delante de tu servidor.
# ProxyFix hace que request.remote_addr sea la IP real de cada persona.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1)

# genai.Client() busca solo la clave en la variable GEMINI_API_KEY.
# Si falta, guardamos el error para avisarlo en el chat (en vez de romper todo).
try:
    cliente = genai.Client()
    error_cliente = None
except Exception as error:
    cliente = None
    error_cliente = str(error)

# Acá guardamos cada conversación en memoria: {id de la charla: chat de Gemini}.
# Si el servidor se reinicia, las charlas se pierden (es lo normal en esta etapa).
charlas = OrderedDict()

# Para el límite de mensajes: {ip: [horas de los últimos mensajes]}
usos = {}


# Contador de mensajes del día (se reinicia solo cada día)
hoy = {"fecha": date.today(), "cantidad": 0, "busquedas": 0}


def supera_tope_diario():
    """Devuelve True si ya se gastó el cupo del día. Protege tu clave de Gemini."""
    if hoy["fecha"] != date.today():
        hoy["fecha"] = date.today()
        hoy["cantidad"] = 0
        hoy["busquedas"] = 0
    if hoy["cantidad"] >= MAX_POR_DIA:
        return True
    hoy["cantidad"] += 1
    return False


# Si Google dice que no hay cupo de búsqueda (429), la apagamos un rato para no insistir.
busqueda_bloqueada = {"hasta": 0}
PAUSA_BUSQUEDA = 3600   # segundos


# La búsqueda de Google en la API gratis no está disponible para los modelos Gemini 3.
# Por defecto usamos el buscador gratis (DuckDuckGo). Si activás facturación en Google AI Studio,
# poné la variable USAR_GOOGLE_SEARCH=1 en Render y vuelve a usar la búsqueda de Google.
USAR_GOOGLE = os.environ.get("USAR_GOOGLE_SEARCH") == "1"


def puede_buscar():
    """True si hay que buscar con Google y todavía queda cupo para hoy (y lo descuenta)."""
    if not USAR_GOOGLE:
        return False
    if time.time() < busqueda_bloqueada["hasta"]:
        return False
    if hoy["fecha"] != date.today():
        hoy["fecha"] = date.today()
        hoy["cantidad"] = 0
        hoy["busquedas"] = 0
    if hoy["busquedas"] >= MAX_BUSQUEDAS_DIA:
        return False
    hoy["busquedas"] += 1
    return True


def pasa_el_limite(ip):
    """Devuelve True si esta persona ya mandó demasiados mensajes en el último minuto."""
    ahora = time.time()
    recientes = [t for t in usos.get(ip, []) if ahora - t < 60]
    if len(recientes) >= LIMITE_POR_MINUTO:
        usos[ip] = recientes
        return True
    recientes.append(ahora)
    usos[ip] = recientes
    return False


MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
         "septiembre", "octubre", "noviembre", "diciembre"]
DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]


def fecha_de_hoy():
    """Fecha actual en Argentina, en palabras (se la damos a la IA en cada mensaje)."""
    try:
        d = datetime.now(ZoneInfo("America/Argentina/Buenos_Aires"))
    except Exception:
        d = datetime.now()
    return f"{DIAS[d.weekday()]} {d.day} de {MESES[d.month - 1]} de {d.year}"


def config_mensaje(buscar):
    """Instrucciones (con la fecha de hoy) y, si corresponde, búsqueda de Google, para UN mensaje."""
    return types.GenerateContentConfig(
        system_instruction=INSTRUCCIONES.replace("__FECHA__", fecha_de_hoy()),
        tools=[types.Tool(google_search=types.GoogleSearch())] if buscar else None,
    )


def armar_consulta(mensaje):
    """Convierte lo que escribió la persona en una consulta corta de buscador (si falla, usa el mensaje tal cual)."""
    try:
        r = cliente.models.generate_content(
            model=MODELO,
            contents=("Convertí este mensaje en una consulta de búsqueda web corta (3 a 8 palabras), en español, "
                      "con el lugar o los nombres propios que mencione. Respondé SOLO la consulta, sin comillas.\n\n"
                      "Mensaje: " + mensaje))
        q = (r.text or "").strip().strip('"').splitlines()[0][:120]
        return q or mensaje
    except Exception as error:
        print("No pude armar la consulta:", error)
        return mensaje


def buscar_tavily(consulta):
    """Opción con clave propia (plan gratis en tavily.com): si existe la variable TAVILY_API_KEY."""
    clave = os.environ.get("TAVILY_API_KEY")
    if not clave:
        return []
    import json
    import urllib.request
    pedido = urllib.request.Request(
        "https://api.tavily.com/search",
        data=json.dumps({"query": consulta, "max_results": 6, "search_depth": "basic"}).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + clave})
    with urllib.request.urlopen(pedido, timeout=15) as r:
        datos = json.loads(r.read().decode())
    return [{"title": x.get("title", ""), "body": (x.get("content") or "")[:300], "href": x.get("url", "")}
            for x in datos.get("results", [])]


def buscar_alternativa(mensaje):
    """Plan B si Google no da cupo. Prueba Tavily (si hay clave) y después varios motores gratis (ddgs)."""
    consulta = armar_consulta(mensaje)
    print("Consulta alternativa:", consulta)
    resultados = []
    try:
        resultados = buscar_tavily(consulta)
    except Exception as error:
        print("Tavily falló:", error)
    if not resultados:
        try:
            from ddgs import DDGS
            for motor in ("duckduckgo", "bing", "brave", "yahoo", "auto"):
                try:
                    resultados = DDGS().text(consulta, region="wt-wt", max_results=6, backend=motor) or []
                except Exception as error:
                    print("Motor", motor, "falló:", error)
                    resultados = []
                if resultados:
                    print("Resultados con el motor:", motor)
                    break
        except Exception as error:
            print("Búsqueda alternativa falló:", error)
    lineas = [f"- {r.get('title','')}: {r.get('body','')} ({r.get('href','')})" for r in resultados]
    return "\n".join(lineas)


ZONA_POR_DEFECTO = "Mar del Plata, Argentina"     # si la persona no dice dónde, buscamos acá
PIDE_LUGAR = re.compile(r"(cerca|cerquit|cercan|d[oó]nde (hay|queda|puedo|consigo|compro)|mapa|ubicaci|c[oó]mo llego|direcci[oó]n|barrio|zona|supermercad|farmaci|restaurant|panader|cafeter|banco|hospital|museo|verduler|carnicer|librer|gimnasio|hotel|heladeri|pizzer|estaci[oó]n de servicio|kiosco|ferreter)", re.I)
TAG_OSM = re.compile(r"^[a-z_]+=[a-z_]+$")
geocodigos = {}
USER_AGENT = "Nina-IA-Demo/1.0 (proyecto estudiantil)"


_getaddrinfo = socket.getaddrinfo


def _ipv4_primero(*args, **kwargs):
    """En algunos servidores gratis IPv6 no sale a internet: probamos siempre IPv4 primero."""
    return sorted(_getaddrinfo(*args, **kwargs), key=lambda x: x[0] != socket.AF_INET)


socket.getaddrinfo = _ipv4_primero

SERVIDORES_OVERPASS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
]


def pedir_json(url, datos=None, timeout=15):
    pedido = urllib.request.Request(url, data=datos, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(pedido, timeout=timeout) as r:
        texto = r.read().decode("utf-8", "replace")
    try:
        return json.loads(texto)
    except ValueError:
        limpio = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", texto)).strip()
        raise ValueError("la respuesta no era JSON: " + repr(limpio[:200]))


def entender_lugar(mensaje):
    """Le pide a Gemini que diga si el mensaje busca lugares físicos y de qué tipo. Devuelve dict o None."""
    try:
        r = cliente.models.generate_content(model=MODELO, contents=(
            "Si el mensaje pide encontrar lugares físicos (comercios, servicios o sitios para visitar) en una zona, "
            'respondé SOLO un JSON como {"es_lugar":true,"tipo":"supermercados","osm":"shop=supermarket",'
            '"zona":"barrio San Carlos, Mar del Plata, Argentina"}. "osm" es UN solo tag de OpenStreetMap con formato '
            "clave=valor (ej: amenity=pharmacy, amenity=restaurant, amenity=cafe, shop=supermarket, shop=bakery, "
            "amenity=bank, amenity=hospital, tourism=museum, leisure=park, amenity=fuel). "
            'Si no pide lugares, respondé {"es_lugar":false}. Si no menciona zona, usá "' + ZONA_POR_DEFECTO + '".\n\n'
            "Mensaje: " + mensaje))
        m = re.search(r"\{.*\}", r.text or "", re.S)
        datos = json.loads(m.group(0)) if m else {}
    except Exception as error:
        print("No pude entender el lugar:", error)
        return None
    if not datos.get("es_lugar"):
        return None
    osm = str(datos.get("osm", "")).strip().lower()
    if not TAG_OSM.match(osm):
        osm = ""
    return {"tipo": str(datos.get("tipo", "lugares"))[:60], "osm": osm,
            "zona": str(datos.get("zona") or ZONA_POR_DEFECTO)[:120]}


def geocodificar(zona):
    """Ubica la zona en el mapa. Si el barrio no aparece, prueba versiones más simples (sin 'barrio', solo la ciudad)."""
    if zona in geocodigos:
        return geocodigos[zona]
    sin_palabra = re.sub(r"\b(barrio|zona|el|la)\b", " ", zona, flags=re.I)
    sin_palabra = re.sub(r"\s+", " ", sin_palabra).strip()
    partes = [p.strip() for p in zona.split(",")]
    candidatos = [zona, sin_palabra, ", ".join(partes[-2:]) if len(partes) > 2 else ""]
    centro = None
    for i, c in enumerate(dict.fromkeys(x for x in candidatos if x)):
        try:
            r = pedir_json("https://nominatim.openstreetmap.org/search?format=json&limit=1&q=" + urllib.parse.quote(c))
        except Exception as error:
            print("Geocodificación falló para", repr(c), ":", error)
            continue
        print("Geocodificación de", repr(c), "->", (r[0]["lat"], r[0]["lon"]) if r else "sin resultados")
        if r:
            centro = (float(r[0]["lat"]), float(r[0]["lon"]))
            break
        time.sleep(1.1)        # Nominatim pide máximo 1 consulta por segundo
    geocodigos[zona] = centro
    return centro


def lugares_cercanos(osm, centro, radio=2000):
    clave, valor = osm.split("=")
    lat, lon = centro
    consulta = (f"[out:json][timeout:15];(node[{clave}={valor}](around:{radio},{lat},{lon});"
                f"way[{clave}={valor}](around:{radio},{lat},{lon}););out center 40;")
    r, ultimo = None, None
    for servidor in SERVIDORES_OVERPASS:
        for metodo in ("POST", "GET"):
            try:
                if metodo == "POST":
                    r = pedir_json(servidor, ("data=" + urllib.parse.quote(consulta)).encode(), 25)
                else:
                    r = pedir_json(servidor + "?data=" + urllib.parse.quote(consulta), None, 25)
                break
            except Exception as error:
                print("Overpass falló en", servidor, metodo, ":", error)
                ultimo = error
        if r is not None:
            break
    if r is None:
        raise ultimo
    lugares, vistos = [], set()
    for e in r.get("elements", []):
        nombre = (e.get("tags") or {}).get("name")
        c = e if "lat" in e else e.get("center")
        if not nombre or not c or nombre in vistos:
            continue
        vistos.add(nombre)
        lugares.append({"nombre": nombre[:80], "lat": c["lat"], "lon": c["lon"]})
    print("Overpass devolvió", len(r.get("elements", [])), "elementos;", len(lugares), "con nombre")
    return lugares[:15]


def lugares_por_nominatim(osm, centro, delta=0.02):
    """Plan B sin Overpass: Nominatim también busca comercios (por tipo) dentro de un cuadrado alrededor del centro."""
    tipo = osm.split("=")[1].replace("_", " ")
    lat, lon = centro
    caja = f"{lon - delta},{lat + delta},{lon + delta},{lat - delta}"
    url = ("https://nominatim.openstreetmap.org/search?format=json&limit=20&bounded=1&viewbox=" + caja +
           "&q=" + urllib.parse.quote(tipo))
    r = pedir_json(url)
    lugares, vistos = [], set()
    for e in r:
        nombre = (e.get("name") or e.get("display_name", "").split(",")[0]).strip()
        if not nombre or nombre in vistos:
            continue
        vistos.add(nombre)
        lugares.append({"nombre": nombre[:80], "lat": float(e["lat"]), "lon": float(e["lon"])})
    print("Nominatim devolvió", len(r), "resultados;", len(lugares), "con nombre")
    return lugares[:15]


def armar_mapa(mensaje):
    """Si el mensaje busca lugares, devuelve {tipo, zona, enlace, centro, lugares}; si no, None."""
    if not PIDE_LUGAR.search(mensaje):
        return None
    info = entender_lugar(mensaje)
    if not info:
        return None
    mapa = {"tipo": info["tipo"], "zona": info["zona"], "centro": None, "lugares": [],
            "enlace": "https://www.google.com/maps/search/?api=1&query=" +
                      urllib.parse.quote(f"{info['tipo']} {info['zona']}")}
    try:
        centro = geocodificar(info["zona"])
        if centro and info["osm"]:
            mapa["centro"] = list(centro)
            try:
                mapa["lugares"] = lugares_cercanos(info["osm"], centro)
            except Exception as error:
                print("Overpass no funcionó, uso Nominatim:", error)
                time.sleep(1.1)
                mapa["lugares"] = lugares_por_nominatim(info["osm"], centro)
    except Exception as error:
        print("Mapa falló:", error)
    return mapa


def fuentes_de(respuesta):
    """Si Gemini buscó en Google, arma una lista de fuentes con links."""
    try:
        trozos = respuesta.candidates[0].grounding_metadata.grounding_chunks or []
    except Exception:
        return ""
    vistos, lineas = set(), []
    for t in trozos:
        web = getattr(t, "web", None)
        if web and web.uri and web.uri not in vistos:
            vistos.add(web.uri)
            titulo = (web.title or "fuente").replace("[", "(").replace("]", ")")
            lineas.append(f"- [{titulo}]({web.uri})")
    return ("\n\n**Fuentes:**\n" + "\n".join(lineas[:5])) if lineas else ""


def enviar(chat, texto, config=None, reintentar=True):
    """Manda un mensaje a Gemini. Si está saturado (503) o limitado (429), reintenta hasta 3 veces.
    'config' sirve para activar la búsqueda en Google solo en este mensaje."""
    ultimo_error = None
    for intento in range(3):
        try:
            if config is not None:
                return chat.send_message(texto, config=config)
            return chat.send_message(texto)
        except Exception as error:
            ultimo_error = error
            texto_error = str(error)
            # Solo vale la pena reintentar si Google está saturado
            if not reintentar or ("503" not in texto_error and "429" not in texto_error):
                break
            time.sleep(2)
    raise ultimo_error


def obtener_chat(id_charla):
    """Devuelve la conversación de esta persona; si es nueva, la crea y le manda las instrucciones."""
    if id_charla in charlas:
        charlas.move_to_end(id_charla)      # la marcamos como "usada hace poco"
        return charlas[id_charla]

    chat = cliente.chats.create(model=MODELO)   # las instrucciones van en cada mensaje (con la fecha de hoy)
    charlas[id_charla] = chat
    while len(charlas) > MAX_CHARLAS:       # si hay demasiadas, borramos la más vieja
        charlas.popitem(last=False)
    return chat


# ---------- Rutas ----------
@app.route("/")
def inicio():
    return send_from_directory("static", "index.html")


@app.route("/sw.js")
def service_worker():
    # Va en la raíz para que pueda controlar toda la app.
    r = send_from_directory("static", "sw.js", mimetype="application/javascript")
    r.headers["Cache-Control"] = "no-cache"
    return r


@app.route("/api/config")
def configuracion():
    """La página le pregunta acá cómo se llama el asistente."""
    return jsonify({"nombre": NOMBRE_IA})


@app.route("/api/chat", methods=["POST"])
def chat():
    if cliente is None:
        return jsonify({"respuesta": "Falta configurar la clave GEMINI_API_KEY en el servidor."}), 500

    datos = request.get_json(silent=True) or {}
    id_charla = str(datos.get("id", ""))[:64]
    mensaje = str(datos.get("mensaje", "")).strip()[:MAX_MENSAJE]

    if not id_charla or not mensaje:
        return jsonify({"respuesta": "Escribí un mensaje para empezar."}), 400

    if pasa_el_limite(request.remote_addr or "desconocida"):
        return jsonify({"respuesta": "Mandaste muchos mensajes seguidos. Esperá un minuto."}), 429

    if supera_tope_diario():
        return jsonify({"respuesta": "Hoy se alcanzó el límite de consultas. Probá mañana."}), 429

    quiere_buscar = bool(datos.get("busqueda"))
    mapa = armar_mapa(mensaje)
    texto_modelo = mensaje
    if mapa and mapa["lugares"]:
        quiere_buscar = False        # ya tenemos datos de lugares reales: no hace falta buscar en la web
        lista = "\n".join("- " + l["nombre"] for l in mapa["lugares"])
        texto_modelo = ("(Datos de OpenStreetMap: " + mapa["tipo"] + " cerca de " + mapa["zona"] + ":\n" + lista +
                        "\nEl mapa con estos puntos se muestra debajo de tu respuesta. Nombrá SOLO lugares de esta lista, "
                        "sin agregar otros de tu memoria, sin inventar direcciones ni horarios, y aclará que pueden faltar lugares.)\n\n" + mensaje)
    aviso = ""
    sin_busqueda = False
    buscar = False
    if quiere_buscar:
        if puede_buscar():
            buscar = True
        else:
            sin_busqueda = True      # Google no da cupo: usamos el plan B directamente

    try:
        chat_actual = obtener_chat(id_charla)
        fuentes = ""
        try:
            if quiere_buscar and not buscar:
                raise RuntimeError("sin cupo de Google")
            respuesta = enviar(chat_actual, texto_modelo, config_mensaje(buscar), reintentar=False)
            if buscar:
                fuentes = fuentes_de(respuesta)
        except Exception as error:
            if not quiere_buscar:
                raise
            # Google falló o no dio cupo: probamos con el plan B (DuckDuckGo) y, si no, sin buscar.
            print("La búsqueda de Google falló:", error)
            if "429" in str(error):
                busqueda_bloqueada["hasta"] = time.time() + PAUSA_BUSQUEDA
                sin_busqueda = True
            extra = buscar_alternativa(mensaje)
            if extra:
                pregunta = ("RESULTADOS DE BÚSQUEDA (web, de hoy):\n" + extra +
                            "\n\nUsá solo los resultados que sean relevantes para la pregunta; si ninguno lo es, decilo y no inventes.\n\nPregunta: " + mensaje)
                aviso = "\n\n*(Busqué con un buscador alternativo.)*"
            else:
                pregunta = ("(Nota interna: para esta pregunta NO pudiste buscar en internet. No digas que buscaste. "
                            "Si piden datos actuales, avisá que pueden estar desactualizados.)\n\n" + mensaje)
                aviso = "\n\n*(No pude buscar en internet esta vez; los datos pueden estar desactualizados.)*"
            respuesta = enviar(chat_actual, pregunta, config_mensaje(False))
        return jsonify({"respuesta": (respuesta.text or "No tengo una respuesta para eso.") + fuentes + aviso,
                        "sin_busqueda": sin_busqueda, "mapa": mapa})
    except Exception as error:
        print("Error con Gemini:", error)    # el detalle queda en la ventana de cmd, no en la página
        return jsonify({"respuesta": "No pude responder en este momento. Probá de nuevo en un rato."}), 503


@app.route("/api/nueva", methods=["POST"])
def nueva():
    """Borra la conversación guardada (botón 'Nueva conversación')."""
    datos = request.get_json(silent=True) or {}
    charlas.pop(str(datos.get("id", "")), None)
    return jsonify({"ok": True})


if __name__ == "__main__":
    if error_cliente:
        print("AVISO: no se encontró la clave. Detalle:", error_cliente)
    # host 127.0.0.1 = solo se puede abrir desde tu propia compu
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 5000)), debug=False)
