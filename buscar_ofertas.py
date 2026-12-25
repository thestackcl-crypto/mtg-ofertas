#!/usr/bin/env python3
"""
Buscador de ofertas de singles de Magic en tiendas chilenas.

Lee el stock de varias tiendas, compara cada carta contra Card Kingdom (misma
edición, número, acabado y condición) y publica una página con:
  - Ofertas: cartas baratas incluso contra la edición más barata que existe.
  - Para revisar: cartas que solo parecen baratas (posible foil promo, precio
    sospechosamente bajo o hay ediciones más baratas), con el motivo.
  - Margen de reventa estimado en The Stack (dólar de venta, IVA y PPM).
  - Estado de cada tienda (cuántas cartas se leyeron y si hubo errores).

Uso:
  python buscar_ofertas.py              # corrida normal (genera docs/)
"""
from __future__ import annotations

import gzip
import html
import json
import math
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urljoin
from urllib.robotparser import RobotFileParser

import requests
import yaml

RAIZ = Path(__file__).resolve().parent
CACHE = RAIZ / ".cache"
HISTORIAL = RAIZ / "state" / "historial.json"
PAGINA = RAIZ / "docs"
UA = "MTGOfertasCL/2.0 (+uso personal; contacto via GitHub)"
_LOCAL = threading.local()


def sesion() -> requests.Session:
    """Una sesión HTTP por hilo (las tiendas se leen en paralelo, una por hilo)."""
    s = getattr(_LOCAL, "s", None)
    if s is None:
        s = _LOCAL.s = requests.Session()
        s.headers.update({"User-Agent": UA, "Accept": "application/json"})
    return s


# ---------------------------------------------------------------- utilidades
def normalizar(texto: str) -> str:
    texto = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode()
    texto = texto.lower().replace("’", "'")
    texto = re.sub(r"[^a-z0-9' /]+", " ", texto)
    return re.sub(r"\s+", " ", texto).strip()


def clp(n: float) -> str:
    return "$" + f"{round(n):,}".replace(",", ".")


def log(*a):
    print(*a, flush=True)


def esperar(segundos: float):
    time.sleep(segundos)


def pedir(metodo: str, url: str, intentos: int = 4, **kw) -> requests.Response | None:
    """Pide una URL con reintentos ante cortes, 429 y errores 5xx.
    Devuelve la respuesta (aunque sea 4xx) o None si nunca respondió."""
    kw.setdefault("timeout", 40)
    ultima = None
    for i in range(intentos):
        try:
            r = sesion().request(metodo, url, **kw)
        except requests.RequestException as e:
            log(f"    … reintento {i + 1}/{intentos} ({type(e).__name__})")
            ultima = None
        else:
            if r.status_code != 429 and r.status_code < 500:
                return r
            ultima = r
            log(f"    … reintento {i + 1}/{intentos} (HTTP {r.status_code})")
        esperar(min(60, 5 * 3 ** i))
    return ultima


# ---------------------------------------------------------------- referencia
# Lista de precios pública de Card Kingdom, con precio por condición:
# nm, ex (≈LP), vg (≈MP), g (≈HP/DMG).
CK_URL = "https://api.cardkingdom.com/api/v2/pricelist"
CONDICIONES = {"NM": "nm", "LP": "ex", "MP": "vg", "HP": "g", "DMG": "g"}
PALABRAS_PROMO = re.compile(
    r"prerelease|promo|launch|buy.a.box|bundle|fnm|friday night|judge|game day|"
    r"release|store championship|lgs|league|gift|arena|intro pack|planeswalker deck|"
    r"standard showdown|play promo|stamp", re.I)


@dataclass
class Impresion:
    codigos: set[str]          # códigos de edición (prefijo del sku de CK, con y sin la F de foil)
    set_name: str              # nombre de edición normalizado
    foil: bool
    precios: dict[str, float]  # nm / ex / vg / g en USD
    variacion: str = ""
    numero: str = ""           # número de colección según el sku de CK, sin ceros a la izquierda
    url: str = ""              # página de la carta en Card Kingdom
    promo: bool = False        # versión promocional (prerelease, promo pack, FNM, etc.)

    def precio(self, cond: str) -> float | None:
        return self.precios.get(CONDICIONES.get(cond, "nm")) or self.precios.get("nm")


def normalizar_numero(n: str) -> str:
    n = (n or "").strip().lower()
    m = re.match(r"0*(\d+)([a-z★]*)$", n)
    return (m.group(1) + m.group(2)) if m else n


def descargar_ck() -> Path:
    """Descarga (1 vez al día) la lista de precios de Card Kingdom, comprimida."""
    CACHE.mkdir(exist_ok=True)
    hoy = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    destino = CACHE / f"ck-{hoy}.json.gz"
    if destino.exists():
        return destino
    for viejo in CACHE.glob("ck-*.json.gz"):
        viejo.unlink()
    log("Descargando lista de precios de Card Kingdom…")
    for intento in range(4):
        try:
            with sesion().get(CK_URL, stream=True, timeout=600) as r:
                r.raise_for_status()
                with gzip.open(destino, "wb") as f:
                    for trozo in r.iter_content(1 << 20):
                        f.write(trozo)
            return destino
        except requests.RequestException as e:
            log(f"  reintento descarga CK ({e})")
            esperar(20 * (intento + 1))
    raise RuntimeError("No se pudo descargar la lista de Card Kingdom")


def crear_impresion(c: dict) -> Impresion | None:
    cv = c.get("condition_values") or {}
    precios = {}
    for k in ("nm", "ex", "vg", "g"):
        try:
            v = float(cv.get(f"{k}_price") or 0)
        except (TypeError, ValueError):
            v = 0
        if v > 0:
            precios[k] = v
    if not precios:
        try:
            v = float(c.get("price_retail") or 0)
        except (TypeError, ValueError):
            v = 0
        if v > 0:
            precios = {"nm": v}
    if not precios:
        return None
    variacion = (c.get("variation") or "")
    vl = variacion.lower()
    if "display commander" in vl or "oversized" in vl:
        return None  # cartas grandes de exhibición: no son la carta jugable
    sku = c.get("sku", "")
    pref, _, num = sku.partition("-")
    pref = pref.lower()
    foil = str(c.get("is_foil")).lower() == "true"
    codigos = {pref} | ({pref[1:]} if foil and pref.startswith("f") else set())
    edicion = c.get("edition", "") or ""
    num = num.split("-")[0]  # p.ej. "054-JP" -> "054"
    promo = normalizar(edicion) in ("promotional", "promo pack") or bool(PALABRAS_PROMO.search(variacion))
    url = c.get("url") or ""
    if url and not url.startswith("http"):
        url = "https://www.cardkingdom.com/" + url.lstrip("/")
    return Impresion(codigos, normalizar(edicion), foil, precios, normalizar(variacion),
                     normalizar_numero(num), url, promo)


def cargar_referencias(ruta: Path) -> dict[str, list[Impresion]]:
    """nombre normalizado -> lista de impresiones de CK con sus precios por condición."""
    import ijson

    refs: dict[str, list[Impresion]] = {}
    with gzip.open(ruta, "rb") as f:
        for c in ijson.items(f, "data.item"):
            imp = crear_impresion(c)
            if not imp:
                continue
            nombres = {normalizar(c["name"])}
            if " // " in c["name"]:
                nombres.add(normalizar(c["name"].split(" // ")[0]))
            for n in nombres:
                refs.setdefault(n, []).append(imp)
    log(f"Referencias Card Kingdom cargadas: {len(refs):,} cartas")
    return refs


@dataclass
class Referencia:
    usd: float                 # precio CK de la edición que calza (o la más barata si no calza)
    edicion: str               # código de edición CK
    exacta: bool               # True si se reconoció la edición de la tienda
    usd_min: float             # edición más barata de la carta (mismo acabado y condición)
    usd_promo: float | None    # versión promo más barata (mismo acabado), si existe
    ck_url: str = ""
    es_promo: bool = False     # la impresión elegida ya es una versión promo


def _por_acabado(imps: list[Impresion], foil: bool | None) -> list[Impresion]:
    if foil is None:          # acabado desconocido: se consideran ambos (gana el más barato)
        return imps
    mismas = [i for i in imps if i.foil == foil]
    return mismas or imps


def _calzan_edicion(imps: list[Impresion], texto: str, codigo: str | None) -> list[Impresion]:
    """Impresiones cuya edición calza con el código o con el nombre de edición de la tienda."""
    n = f" {normalizar(texto)} "
    codigos = {c.lower() for c in re.findall(r"[\[\(]([A-Za-z0-9]{2,6})(?:\s*[-#]\s*[^\]\)]*)?[\]\)]", texto)}
    if codigo:
        codigos.add(codigo.lower())
    # nombres de edición entre corchetes, p.ej. "[FINAL FANTASY Commander]"
    entre = [normalizar(x) for x in re.findall(r"\[([^\]]{6,})\]", texto)]
    salida = []
    for i in imps:
        if i.codigos & codigos:
            salida.append(i)
        elif len(i.set_name) > 4 and f" {i.set_name} " in n:
            salida.append(i)
        elif any(len(e) >= 8 and (i.set_name.startswith(e) or e.startswith(i.set_name)) for e in entre if i.set_name):
            salida.append(i)
    return salida


def evaluar(imps: list[Impresion], texto: str, foil: bool | None, cond: str = "NM",
            codigo: str | None = None, numero: str | None = None) -> Referencia | None:
    """Precio CK de la carta de la tienda.
    1) Busca la edición (por código o nombre) y, si hay número de colección, la impresión exacta.
    2) Dentro de esa edición aplica el acabado; si la edición solo existe en foil, usa esa.
    3) Si no reconoce la edición, usa la más barata (conservador)."""
    calzan = _calzan_edicion(imps, texto, codigo)
    if calzan and numero:
        num = normalizar_numero(numero)
        exactas = [i for i in calzan if i.numero == num]
        if exactas:
            calzan = exactas
    candidatas = _por_acabado(calzan, foil) if calzan else _por_acabado(imps, foil)
    precios = [(i.precio(cond), i) for i in candidatas if i.precio(cond)]
    if not precios:
        return None
    usd, imp = min(precios, key=lambda x: x[0])
    todos = [i.precio(cond) for i in _por_acabado(imps, foil) if i.precio(cond)]
    promos = [i.precio(cond) for i in imps
              if i.promo and (foil is None or i.foil == foil) and i.precio(cond)]
    return Referencia(
        usd=usd, edicion=sorted(imp.codigos, key=len)[0].upper(), exacta=bool(calzan),
        usd_min=min(todos) if todos else usd, usd_promo=min(promos) if promos else None,
        ck_url=imp.url, es_promo=imp.promo)


# ---------------------------------------------------------------- tiendas
@dataclass
class Carta:
    tienda: str
    titulo: str
    carta: str
    precio: int
    ref: Referencia
    foil: bool | None
    idioma: str
    condicion: str
    url: str
    clave: str


@dataclass
class EstadoTienda:
    nombre: str
    plataforma: str
    url: str
    estado: str = "pendiente"     # ok / incompleta / error / bloqueada
    singles: int = 0
    paginas: int = 0
    nota: str = ""


ESTADOS: list[EstadoTienda] = []


def permitido_por_robots(base: str, ruta: str) -> bool:
    rp = RobotFileParser()
    r = pedir("GET", urljoin(base, "/robots.txt"), intentos=2, timeout=20)
    if r is None or r.status_code >= 400:
        return True  # sin robots.txt = sin restricciones declaradas
    rp.parse(r.text.splitlines())
    return rp.can_fetch(UA, urljoin(base, ruta))


SEPARADORES = re.compile(r"\s*[\[\(\|]|\s+-\s+|\s+–\s+|\s+—\s+|\s+·\s+")
PREFIJOS = re.compile(r"^(mtg|magic|single|carta)\s*[:\-]?\s*", re.I)
IDIOMAS = {
    "espanol": "ES", "spanish": "ES", "ingles": "EN", "english": "EN",
    "japones": "JA", "japanese": "JA", "portugues": "PT", "italiano": "IT", "italian": "IT",
    "aleman": "DE", "german": "DE", "frances": "FR", "french": "FR", "chino": "ZH",
    "coreano": "KO", "korean": "KO", "ruso": "RU", "russian": "RU",
}
CODIGOS_IDIOMA = {"en": "EN", "es": "ES", "sp": "ES", "jp": "JA", "ja": "JA", "pt": "PT",
                  "it": "IT", "de": "DE", "fr": "FR", "zh": "ZH", "cs": "ZH", "ko": "KO", "ru": "RU"}
OTROS_JUEGOS = re.compile(r"pokemon|pok[eé]mon|yu-?gi|one piece|lorcana|flesh|digimon|riftbound|"
                          r"star wars|dragon ball|weiss|union arena|gundam|altered|sorcery|mitos", re.I)


def extraer_nombre(titulo: str) -> str:
    t = PREFIJOS.sub("", titulo.strip())
    t = PREFIJOS.sub("", t)
    return SEPARADORES.split(t, maxsplit=1)[0].strip()


def detectar_idioma(texto: str) -> str:
    n = normalizar(texto)
    palabras = n.split()
    for clave, cod in IDIOMAS.items():
        if clave in palabras:
            return cod
    return "—"


def detectar_condicion(texto: str) -> str:
    n = normalizar(texto)
    if re.search(r"near mint|\bnm\b|\bmint\b", n):
        return "NM"
    if re.search(r"lightly|slightly|\blp\b|\bsp\b|\bex\b|excellent|ligeramente", n):
        return "LP"
    if re.search(r"moderately|\bmp\b|\bvg\b|very good|moderadamente|played", n):
        return "MP"
    if re.search(r"heavily|\bhp\b|damaged|\bdmg\b|\bpo\b|\bgd\b|\bg\b|muy jugada|danad", n):
        return "HP"
    return "NM"  # sin dato: se asume NM (es lo que suelen publicar las tiendas)


def detectar_foil(texto: str, nombre: str = "") -> bool | None:
    """True si la tienda dice foil, False si dice explícitamente normal/non-foil,
    None si no lo dice. En mazos Commander recientes la versión foil es la común
    (y barata) y la normal es la variante cara: sin dato NO se asume 'normal'.
    Se buscan palabras completas y se quita antes el nombre de la carta: "Primal Surge"
    o "Scythe of the Wretched" no son foils por tener "surge" o "etched" en el nombre."""
    t = texto.lower()
    if nombre:
        t = t.replace(nombre.lower(), " ")
    if re.search(r"\bnon.?foil\b|\bno foil\b|\bsin foil\b|\bnormal\b|\bregular\b", t):
        return False
    if re.search(r"\bfoil\b|\bfoils\b|\bfoil-|\betched\b|\bsurge foil|\bgalaxy foil|\btextured\b|\bconfetti foil", t):
        return True
    return None


SKU_WOO = re.compile(r"^([A-Z0-9]{2,6})-([0-9]+[A-Za-z★]*)-(NM|LP|MP|HP|DMG|EX|VG|SP|PL|PO)-([A-Z]{2})(-F)?$", re.I)


def leer_sku_woo(sku: str) -> dict | None:
    """SKU tipo OnPlay: 'AVR-189-NM-EN' (normal) o 'TRK-102-NM-ES-F' (foil)."""
    m = SKU_WOO.match((sku or "").strip())
    if not m:
        return None
    return {"codigo": m.group(1), "numero": m.group(2), "foil": bool(m.group(5))}


def acabado_variante(p: dict, v: dict) -> bool | None:
    """Acabado de una variante Shopify. Paytowin publica 'Near Mint' y 'Near Mint Foil'
    como variantes con SKU ...-NF-... / ...-FO-...; Piedra Bruja pone 'Foil' en el SKU.
    Si el producto tiene variantes foil, la que no dice foil es normal."""
    sku = (v.get("sku") or "").upper()
    if re.search(r"NON-?FOIL|(^|-)NF(-|$)", sku):
        return False
    if re.search(r"FOIL|(^|-)FO(-|$)", sku):
        return True
    propio = detectar_foil(f"{p['title']} {v.get('title', '')}", extraer_nombre(p["title"]))
    if propio is not None:
        return propio
    hay_foil = any("foil" in (x.get("title") or "").lower() for x in p.get("variants", []))
    return False if hay_foil else None


def numero_en_titulo(texto: str) -> tuple[str | None, str | None]:
    """Código y número de colección escritos en el título, p.ej. '[C16 - 26]' o '(OTJ) #303'."""
    m = re.search(r"[\[\(]([A-Za-z0-9]{2,6})\s*[-#]\s*([0-9]+[a-z★]?)\s*[\]\)]", texto)
    if m:
        return m.group(1), m.group(2)
    return None, None


def _excluido(titulo: str, excluir: list[str]) -> bool:
    t = f" {normalizar(titulo)} "
    return any(f" {x} " in t for x in excluir)


def nota_corte(pagina: int, r) -> str:
    if r is not None and r.status_code in (401, 403) and pagina == 1:
        return f"La tienda cerró el acceso público a su catálogo (HTTP {r.status_code})"
    return f"Se cortó en la página {pagina} ({'sin respuesta' if r is None else f'HTTP {r.status_code}'})"


def leer_shopify(tienda: dict, cfg: dict, refs, est: EstadoTienda) -> list[Carta]:
    base = tienda["url"].rstrip("/")
    if not permitido_por_robots(base, "/products.json"):
        est.estado, est.nota = "bloqueada", "Su robots.txt no permite la lectura automática"
        return []
    filtro = [normalizar(f) for f in tienda.get("filtro", [])]
    excluir = [normalizar(x) for x in cfg.get("excluir_si_contiene", [])]
    cartas: list[Carta] = []
    # Shopify entrega como máximo 100 páginas de 250 productos (25.000 productos).
    for pagina in range(1, tienda.get("max_paginas", 100) + 1):
        r = pedir("GET", f"{base}/products.json", params={"limit": 250, "page": pagina})
        if r is None or r.status_code != 200:
            est.estado = "incompleta"
            est.nota = nota_corte(pagina, r)
            break
        try:
            productos = r.json().get("products", [])
        except ValueError:
            est.estado, est.nota = "incompleta", f"Respuesta inválida en la página {pagina}"
            break
        if not productos:
            break
        est.paginas = pagina
        for p in productos:
            meta = normalizar(" ".join([p.get("product_type", ""), " ".join(p.get("tags", []) if isinstance(p.get("tags"), list) else [str(p.get("tags", ""))]), p["title"]]))
            if filtro and not any(f in meta for f in filtro):
                continue
            if OTROS_JUEGOS.search(p.get("product_type", "") or "") or _excluido(p["title"], excluir):
                continue
            est.singles += 1
            nombre = extraer_nombre(p["title"])
            imps = refs.get(normalizar(nombre))
            if not imps:
                continue
            tags = p.get("tags", [])
            tags = tags if isinstance(tags, list) else [str(tags)]
            codigo, numero = numero_en_titulo(p["title"])
            for v in p.get("variants", []):
                if not v.get("available"):
                    continue
                texto = " ".join([p["title"], v.get("title", ""), f"[{p.get('product_type', '')}]", " ".join(tags)])
                # Algunas tiendas ponen "Foil" en los tags de TODAS las cartas:
                # el acabado se decide por título, variante y SKU.
                foil = acabado_variante(p, v)
                cond = detectar_condicion(f"{v.get('title', '')} {p['title']}")
                ref = evaluar(imps, texto, foil, cond, codigo, numero)
                if not ref:
                    continue
                try:
                    precio = round(float(v["price"]))
                except (TypeError, ValueError, KeyError):
                    continue
                cartas.append(Carta(
                    tienda=tienda["nombre"], titulo=p["title"], carta=nombre, precio=precio, ref=ref,
                    foil=foil, idioma=detectar_idioma(texto), condicion=cond,
                    url=f"{base}/products/{p['handle']}?variant={v['id']}", clave=f"{base}|{v['id']}"))
        esperar(tienda.get("pausa", 0.8))
    else:
        if est.estado == "pendiente":
            est.nota = ("Shopify entrega como máximo 25.000 productos: puede que falten cartas "
                        "de esta tienda")
    return cartas


def _limpiar_html(t: str) -> str:
    return html.unescape(t or "").replace("–", "-").replace("—", "-")


def leer_woocommerce(tienda: dict, cfg: dict, refs, est: EstadoTienda) -> list[Carta]:
    """Usa la Store API pública de WooCommerce (/wp-json/wc/store/v1)."""
    base = tienda["url"].rstrip("/")
    api = f"{base}/wp-json/wc/store/v1"
    if not permitido_por_robots(base, "/wp-json/wc/store/v1/products"):
        est.estado, est.nota = "bloqueada", "Su robots.txt no permite la lectura automática"
        return []
    cats = []
    for pg in range(1, 30):
        r = pedir("GET", f"{api}/products/categories", params={"per_page": 100, "page": pg})
        if r is None or r.status_code != 200:
            if pg == 1 and not tienda.get("categorias"):
                est.estado = "error"
                est.nota = "No pude leer sus categorías (" + ("sin respuesta" if r is None else f"HTTP {r.status_code}") + \
                    "). Se reintenta en la próxima búsqueda."
                return []
            break
        try:
            lote = r.json()
        except ValueError:
            break
        if not isinstance(lote, list) or not lote:
            break
        cats += lote
    filtro = [normalizar(f) for f in tienda.get("filtro", ["single"])]
    raiz = {int(x) for x in tienda.get("categorias", [])} or {
        c["id"] for c in cats
        if any(f in normalizar(c["name"]) for f in filtro) and not OTROS_JUEGOS.search(c["name"])}
    # incluir subcategorías (muchas tiendas ordenan los singles por edición)
    elegidas, cambio = set(raiz), True
    while cambio:
        nuevas = {c["id"] for c in cats if c.get("parent") in elegidas} - elegidas
        elegidas |= nuevas
        cambio = bool(nuevas)
    ids = [str(i) for i in sorted(elegidas)]
    # WooCommerce ya incluye las subcategorías al filtrar por la categoría madre. Una lista
    # muy larga (OnPlay tiene 360 subcategorías) hace que la tienda responda con error 500.
    if len(",".join(ids)) > 300:
        ids = [str(i) for i in sorted(raiz)]
    if not ids:
        est.estado, est.nota = "error", "No encontré la categoría de singles"
        return []
    excluir = [normalizar(x) for x in cfg.get("excluir_si_contiene", [])]
    cartas: list[Carta] = []
    for pagina in range(1, tienda.get("max_paginas", 400) + 1):
        r = pedir("GET", f"{api}/products", params={
            "per_page": 100, "page": pagina, "category": ",".join(ids), "stock_status": "instock"})
        if r is None or r.status_code not in (200, 400):
            est.estado = "incompleta"
            est.nota = nota_corte(pagina, r)
            break
        try:
            productos = r.json() if r.status_code == 200 else []
        except ValueError:
            est.estado, est.nota = "incompleta", f"Respuesta inválida en la página {pagina}"
            break
        if not productos:
            break
        est.paginas = pagina
        for p in productos:
            if not p.get("is_in_stock"):
                continue
            titulo = _limpiar_html(p.get("name", ""))
            if _excluido(titulo, excluir):
                continue
            atrib = {normalizar(a["name"]).replace("pa_", ""): " ".join(t["name"] for t in a.get("terms", []))
                     for a in p.get("attributes", [])}
            nombre = extraer_nombre(titulo)
            est.singles += 1
            imps = refs.get(normalizar(nombre))
            if not imps:
                continue
            # "Edicion", "Edición Magic", "Expansion"... cada tienda lo llama distinto
            edicion = next((v for k, v in atrib.items()
                            if k.startswith(("edicion", "edition", "expansion", "set"))), "")
            if not edicion:  # algunas tiendas usan la categoría como edición
                edicion = next((_limpiar_html(c["name"]) for c in p.get("categories", [])
                                if not any(f in normalizar(c["name"]) for f in filtro)), "")
            numero = next((v for k, v in atrib.items() if k.startswith(("numero", "number", "collector"))), "") or None
            texto = f"{titulo} [{edicion}]"
            terminos = next((a.get("terms", []) for a in p.get("attributes", [])
                             if normalizar(a["name"]).replace("pa_", "").startswith(("foil", "acabado", "finish"))), [])
            if len(terminos) > 1:      # p.ej. Card Nexus marca "Foil/No Foil" a la vez: no se sabe
                foil = None
            elif terminos:
                foil = detectar_foil(terminos[0]["name"])
            else:
                foil = detectar_foil(titulo, nombre)
            codigo = None
            info_sku = leer_sku_woo(p.get("sku", ""))
            if info_sku:   # el SKU dice edición, número y si es foil (sin "-F" es normal)
                codigo, numero = info_sku["codigo"], numero or info_sku["numero"]
                if not terminos:
                    foil = info_sku["foil"]
            cond = detectar_condicion(" ".join(v for k, v in atrib.items()
                                              if k.startswith(("condicion", "estado", "condition"))) + " " + titulo)
            ref = evaluar(imps, texto, foil, cond, codigo, numero)
            if not ref:
                continue
            pr = p.get("prices") or {}
            try:
                precio = int(pr["price"]) / (10 ** int(pr.get("currency_minor_unit", 0)))
            except (KeyError, TypeError, ValueError):
                continue
            idioma = detectar_idioma(" ".join(v for k, v in atrib.items() if k.startswith(("idioma", "language"))) + " " + titulo)
            cartas.append(Carta(
                tienda=tienda["nombre"], titulo=titulo, carta=nombre, precio=round(precio), ref=ref,
                foil=foil, idioma=idioma, condicion=cond, url=p.get("permalink", base), clave=f"{base}|{p['id']}"))
        esperar(tienda.get("pausa", 0.8))
    return cartas


_JUMPSELLER = threading.Lock()


def _mcp(base: str, herramienta: str, argumentos: dict) -> list | dict | None:
    """Llama una herramienta del acceso público para programas de Jumpseller (/api/mcp)."""
    cuerpo = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": herramienta, "arguments": argumentos}}
    # Las tiendas Jumpseller comparten un límite de velocidad (respondían 429 al leer tres a
    # la vez), así que sus páginas se piden de a una entre todas.
    with _JUMPSELLER:
        r = pedir("POST", f"{base}/api/mcp", json=cuerpo,
                  headers={"Accept": "application/json, text/event-stream", "Content-Type": "application/json"})
        esperar(0.4)
    if r is None or r.status_code != 200:
        return None
    try:
        res = r.json().get("result") or {}
        if res.get("isError"):
            return None
        return json.loads(res["content"][0]["text"])
    except (ValueError, KeyError, IndexError, TypeError):
        return None


CONDICION_JUMPSELLER = {"NM": "NM", "M": "NM", "EX": "LP", "LP": "LP", "SP": "LP", "VG": "MP", "MP": "MP",
                        "G": "HP", "GD": "HP", "HP": "HP", "PO": "HP", "DMG": "HP", "D": "HP"}


def interpretar_jumpseller(p: dict) -> dict | None:
    """Nombre tipo 'Charix, the Raging Isle (foil) | EN | NM | ZNR' y SKU tipo 'ZNR49FENNM'."""
    nombre_completo = p.get("name") or ""
    partes = [x.strip() for x in nombre_completo.split("|")]
    if len(partes) < 4:
        return None
    cabeza, idioma_txt, cond_txt, codigo = partes[0], partes[1], partes[2], partes[-1]
    nombre = re.split(r"\s*\(", cabeza, maxsplit=1)[0].strip()
    extra = " ".join(re.findall(r"\(([^)]*)\)", cabeza))
    sku = (p.get("sku") or "").upper()
    m = re.search(r"([FN])([A-Z]{2})([A-Z]{1,3})$", sku)
    if m:
        foil = m.group(1) == "F"
    else:
        foil = detectar_foil(extra) if extra else False
    # número de colección desde el permalink: ...-{set}-{numero}[-foil]-{idioma}-{cond}
    numero = None
    perm = (p.get("permalink") or "").lower()
    mp = re.search(rf"-{re.escape(codigo.lower())}-([0-9]+[a-z★%0-9]*?)(?:-foil|-etched)?-[a-z]{{2}}-[a-z]{{1,3}}$", perm)
    if mp:
        numero = re.sub(r"%[0-9a-f]{2}", "", mp.group(1))
    il = normalizar(idioma_txt)
    idioma = IDIOMAS.get(il) or CODIGOS_IDIOMA.get(il) or detectar_idioma(idioma_txt)
    cond = CONDICION_JUMPSELLER.get(cond_txt.upper().strip(), detectar_condicion(cond_txt))
    return {"nombre": nombre, "extra": extra, "codigo": codigo, "numero": numero,
            "foil": foil, "idioma": idioma, "condicion": cond}


def leer_jumpseller(tienda: dict, cfg: dict, refs, est: EstadoTienda) -> list[Carta]:
    base = tienda["url"].rstrip("/")
    if not permitido_por_robots(base, "/api/mcp"):
        est.estado, est.nota = "bloqueada", "Su robots.txt no permite la lectura automática"
        return []
    excluir = [normalizar(x) for x in cfg.get("excluir_si_contiene", [])]
    cartas: list[Carta] = []
    for pagina in range(1, tienda.get("max_paginas", 600) + 1):
        lote = _mcp(base, "list_products", {"page": pagina, "limit": 100})
        if lote is None:
            est.estado, est.nota = "incompleta", f"Se cortó en la página {pagina}"
            break
        if not lote:
            break
        est.paginas = pagina
        for item in lote:
            p = item.get("product", item) if isinstance(item, dict) else {}
            if not p.get("stock_available"):
                continue
            marca = (p.get("brand") or "").lower()
            if marca and "magic" not in marca:
                continue
            info = interpretar_jumpseller(p)
            if not info or _excluido(info["nombre"], excluir):
                continue
            est.singles += 1
            imps = refs.get(normalizar(info["nombre"]))
            if not imps:
                continue
            ref = evaluar(imps, f"{info['nombre']} ({info['extra']})", info["foil"], info["condicion"],
                          info["codigo"], info["numero"])
            if not ref:
                continue
            try:
                precio = round(float(p["price"]))
            except (KeyError, TypeError, ValueError):
                continue
            cartas.append(Carta(
                tienda=tienda["nombre"], titulo=p.get("name", ""), carta=info["nombre"], precio=precio, ref=ref,
                foil=info["foil"], idioma=info["idioma"], condicion=info["condicion"],
                url=p.get("url") or f"{base}/{p.get('permalink', '')}", clave=f"{base}|{p.get('id')}"))
        esperar(tienda.get("pausa", 0.2))
    return cartas


LECTORES = {"shopify": leer_shopify, "woocommerce": leer_woocommerce, "jumpseller": leer_jumpseller}


# ---------------------------------------------------------------- clasificación
def redondear_10(x: float) -> int:
    return int(math.ceil(x / 10.0) * 10)


def clasificar(c: Carta, cfg: dict, dolar: float) -> dict | None:
    """Decide si la carta entra a la página y en qué sección, con sus motivos y margen."""
    umbral = cfg.get("descuento_minimo", 0.40)
    minimo = cfg.get("referencia_minima_clp", 5000)
    ref = c.ref
    ref_clp = ref.usd * dolar
    if ref_clp < minimo or c.precio <= 0 or c.precio > ref_clp * (1 - umbral):
        return None
    pesos_por_dolar = c.precio / ref.usd
    motivos = []
    if pesos_por_dolar < cfg.get("precio_sospechoso_por_dolar", 150):
        motivos.append("Precio muy bajo: puede ser un error de la tienda o una carta distinta. Confírmalo antes de ir.")
    promo_peligro = (c.foil is not False and ref.exacta and not ref.es_promo and ref.usd_promo is not None
                     and c.precio > ref.usd_promo * dolar * (1 - umbral))
    if promo_peligro:
        motivos.append(f"Puede ser el foil promocional (en CK vale US${ref.usd_promo:.2f}). Revisa si tiene sello o fecha.")
    barata_contra_min = c.precio <= ref.usd_min * dolar * (1 - umbral)
    if not barata_contra_min and not promo_peligro:
        motivos.append(f"Solo es barata contra su edición. La edición más barata vale US${ref.usd_min:.2f} en CK.")
    if not ref.exacta:
        motivos_ed = "La tienda no indica la edición: se comparó contra la más barata."
    else:
        motivos_ed = ""
    seccion = "oferta" if not motivos else "revisar"

    # Margen de reventa en The Stack: vende a CK × dólar de venta, redondeado a la decena.
    rv = cfg.get("reventa", {}) or {}
    usd_venta = ref.usd
    if promo_peligro:
        usd_venta = min(usd_venta, ref.usd_promo)
    if not barata_contra_min and not ref.exacta:
        usd_venta = ref.usd_min
    venta = redondear_10(usd_venta * rv.get("dolar_venta", 800))
    iva, ppm, comision = rv.get("iva", 0.19), rv.get("ppm", 0.01), rv.get("comision_pago", 0.0)
    neto = venta / (1 + iva) - venta * ppm - venta * comision
    ganancia = neto - c.precio - rv.get("costo_extra_por_carta", 0)
    if ganancia < 0 and cfg.get("ocultar_sin_ganancia", True):
        return None  # p.ej. foils que en realidad son la promo barata: no conviene comprarlas
    return {
        "seccion": seccion, "motivos": motivos, "nota_edicion": motivos_ed,
        "pesos_por_dolar": round(pesos_por_dolar), "descuento": round((1 - c.precio / ref_clp) * 100),
        "venta": venta, "ganancia": round(ganancia), "margen": round(ganancia / c.precio * 100) if c.precio else 0,
    }


# ---------------------------------------------------------------- historial
def cargar_historial() -> dict:
    try:
        return json.loads(HISTORIAL.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def actualizar_historial(hist: dict, vigentes: dict[str, int], ahora: datetime) -> dict:
    """clave -> {desde, precio, antes}. Olvida las que ya no están en la página."""
    nuevo = {}
    for clave, precio in vigentes.items():
        h = hist.get(clave)
        if h:
            previos = [x for x in (h.get("precio"), h.get("antes")) if x]
            mayor = max(previos) if previos else None
            nuevo[clave] = {"desde": h["desde"], "precio": precio,
                            "antes": mayor if mayor and mayor > precio else None}
        else:
            nuevo[clave] = {"desde": ahora.isoformat(timespec="minutes"), "precio": precio, "antes": None}
    return nuevo


def guardar_historial(hist: dict):
    HISTORIAL.parent.mkdir(exist_ok=True)
    HISTORIAL.write_text(json.dumps(hist, indent=1, ensure_ascii=False, sort_keys=True), encoding="utf-8")


# ---------------------------------------------------------------- página web
def url_imagen(nombre: str, codigo: str) -> str:
    base = "https://api.scryfall.com/cards/named?format=image&version=small&exact=" + quote(nombre)
    return base + (f"&set={quote(codigo.lower())}" if codigo else "")


def bajo_de(h: dict, precio: int) -> int | None:
    """Precio anterior si la carta bajó desde que apareció en la página."""
    previos = [x for x in (h.get("precio"), h.get("antes")) if x]
    mayor = max(previos) if previos else None
    return mayor if mayor and mayor > precio else None


def armar_filas(cartas: list[Carta], cfg: dict, dolar: float, hist: dict, ahora: datetime) -> list[dict]:
    filas = []
    horas_nueva = cfg.get("horas_nueva", 24)
    for c in cartas:
        k = clasificar(c, cfg, dolar)
        if not k:
            continue
        h = hist.get(c.clave) or {}
        try:
            desde = datetime.fromisoformat(h["desde"]) if h.get("desde") else ahora
        except ValueError:
            desde = ahora
        filas.append({
            "clave": c.clave, "tienda": c.tienda, "carta": c.carta, "titulo": c.titulo,
            "edicion": c.ref.edicion, "edicion_exacta": c.ref.exacta,
            "acabado": {True: "Foil", False: "Normal", None: "Sin dato"}[c.foil],
            "idioma": c.idioma, "condicion": c.condicion, "precio": c.precio,
            "ck_usd": round(c.ref.usd, 2), "ck_min_usd": round(c.ref.usd_min, 2),
            "ck_promo_usd": round(c.ref.usd_promo, 2) if c.ref.usd_promo else None,
            "url": c.url, "ck_url": c.ref.ck_url, "img": url_imagen(c.carta, c.ref.edicion),
            "img_sin_set": url_imagen(c.carta, ""),
            "nueva": (ahora - desde) <= timedelta(hours=horas_nueva), "desde": desde.isoformat(timespec="minutes"),
            "bajo_de": bajo_de(h, c.precio),
            **k,
        })
    # Ofertas primero, ordenadas por ganancia estimada
    filas.sort(key=lambda f: (f["seccion"] != "oferta", -f["ganancia"]))
    return filas


def generar_pagina(filas: list[dict], dolar: float, cfg: dict, ahora: datetime):
    from zoneinfo import ZoneInfo
    rv = cfg.get("reventa", {}) or {}
    datos = {
        "fecha": ahora.astimezone(ZoneInfo("America/Santiago")).strftime("%d-%m-%Y %H:%M"),
        "dolar": dolar, "umbral": round(cfg.get("descuento_minimo", 0.40) * 100),
        "reventa": {"dolar_venta": rv.get("dolar_venta", 800), "iva": rv.get("iva", 0.19),
                    "ppm": rv.get("ppm", 0.01), "comision_pago": rv.get("comision_pago", 0.0)},
        "tiendas": [e.__dict__ for e in ESTADOS],
        "ofertas": filas,
    }
    PAGINA.mkdir(exist_ok=True)
    plantilla = (RAIZ / "plantilla.html").read_text(encoding="utf-8")
    js = json.dumps(datos, ensure_ascii=False).replace("</", "<\\/")
    (PAGINA / "index.html").write_text(plantilla.replace("__DATOS__", js), encoding="utf-8")
    (PAGINA / "ofertas.json").write_text(json.dumps(datos, ensure_ascii=False, indent=1), encoding="utf-8")
    n_of = sum(f["seccion"] == "oferta" for f in filas)
    log(f"Página generada: {n_of} ofertas y {len(filas) - n_of} para revisar")


# ---------------------------------------------------------------- main
def dolar_ck(cfg) -> float:
    return float(cfg.get("dolar_ck", 800))


def main() -> int:
    cfg = yaml.safe_load((RAIZ / "config.yaml").read_text(encoding="utf-8"))
    dolar = dolar_ck(cfg)
    log(f"Dólar CK: {clp(dolar)}")
    refs = cargar_referencias(descargar_ck())

    def leer(t: dict, est: EstadoTienda) -> list[Carta]:
        lector = LECTORES.get(est.plataforma)
        if not lector:
            est.estado, est.nota = "error", f"Plataforma '{est.plataforma}' no soportada"
            return []
        inicio = time.time()
        leidas: list[Carta] = []
        try:
            leidas = lector(t, cfg, refs, est)
            if est.estado == "incompleta" and not est.singles:
                est.estado = "error"
            if est.estado == "pendiente":
                est.estado = "ok" if est.singles else "error"
                if not est.singles:
                    est.nota = est.nota or "No se encontraron singles de Magic"
        except Exception as e:  # noqa: BLE001  — una tienda caída no detiene a las demás
            est.estado, est.nota = "error", f"{type(e).__name__}: {e}"[:200]
        log(f"  {'✓' if est.estado == 'ok' else '⚠'} {est.nombre}: {est.singles} singles, "
            f"{est.paginas} páginas, {round(time.time() - inicio)} s {est.nota}")
        return leidas

    tareas = []
    for t in cfg.get("tiendas", []):
        est = EstadoTienda(t["nombre"], t.get("plataforma", "").lower(), t["url"])
        ESTADOS.append(est)
        tareas.append((t, est))
    # Cada tienda es un sitio distinto: se leen varias a la vez, pero a cada una
    # se le pide de a una página con pausa, igual que antes.
    cartas: list[Carta] = []
    with ThreadPoolExecutor(max_workers=cfg.get("tiendas_en_paralelo", 4)) as ex:
        for leidas in ex.map(lambda x: leer(*x), tareas):
            cartas += leidas

    ahora = datetime.now(timezone.utc)
    hist = cargar_historial()
    filas = armar_filas(cartas, cfg, dolar, hist, ahora)
    hist = actualizar_historial(hist, {f["clave"]: f["precio"] for f in filas}, ahora)
    guardar_historial(hist)
    generar_pagina(filas, dolar, cfg, ahora)
    return 0


if __name__ == "__main__":
    sys.exit(main())
