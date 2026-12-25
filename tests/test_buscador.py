"""Pruebas del buscador con datos en el formato real de Card Kingdom, Shopify,
WooCommerce y Jumpseller. No se conectan a internet."""
import gzip
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import buscar_ofertas as b  # noqa: E402

DOLAR = 800
CFG = {"descuento_minimo": 0.40, "referencia_minima_clp": 5000, "precio_sospechoso_por_dolar": 150,
       "excluir_si_contiene": ["booster", "token", "proxy"],
       "reventa": {"dolar_venta": 800, "iva": 0.19, "ppm": 0.01, "comision_pago": 0.0}}


def ck(nombre, sku, edicion, foil, nm, ex=None, variacion="", url=""):
    return {"name": nombre, "sku": sku, "edition": edicion, "variation": variacion,
            "is_foil": "true" if foil else "false", "price_retail": str(nm), "url": url,
            "condition_values": {"nm_price": str(nm), "ex_price": str(ex or nm * 0.8),
                                 "vg_price": str(nm * 0.6), "g_price": str(nm * 0.4)}}


CK_ITEMS = [
    # Sol Ring: muchas ediciones, una cara (Mirrodin) y otras baratas
    ck("Sol Ring", "MRD-274", "Mirrodin", False, 30.0),
    ck("Sol Ring", "C21-263", "Commander 2021", False, 1.5),
    ck("Sol Ring", "FC21-263", "Commander 2021", True, 4.0),
    # Carta con promo foil cara y foil normal barato
    ck("Llanowar Elves", "DOM-168", "Dominaria", False, 0.5),
    ck("Llanowar Elves", "FDOM-168", "Dominaria", True, 2.0),
    ck("Llanowar Elves", "PDOM-168", "Promotional", True, 40.0, variacion="Prerelease Foil"),
    # Carta con dos números en la misma edición (normal y borderless)
    ck("Warrior's Resolve", "FDN-022", "Foundations", False, 0.3),
    ck("Warrior's Resolve", "FDN-301", "Foundations", False, 12.0, variacion="Borderless",
       url="mtg/foundations-variants/warriors-resolve-borderless"),
    # Commander: foil barato, normal caro
    ck("Kalemne, Disciple of Iroas", "C15-003", "Commander 2015", False, 7.99),
    ck("Kalemne, Disciple of Iroas", "FC15-003", "Commander 2015", True, 5.0),
    # Carta de exhibición que se debe ignorar
    ck("Sol Ring", "OC21-263", "Commander 2021", False, 99.0, variacion="Display Commander - Oversized"),
    ck("Charix, the Raging Isle", "ZNR-049", "Zendikar Rising", False, 1.0),
    ck("Charix, the Raging Isle", "FZNR-049", "Zendikar Rising", True, 15.0),
]


def refs():
    with tempfile.TemporaryDirectory() as d:
        ruta = Path(d) / "ck.json.gz"
        with gzip.open(ruta, "wt") as f:
            json.dump({"data": CK_ITEMS}, f)
        return b.cargar_referencias(ruta)


class R:
    def __init__(self, data, status=200):
        self._d, self.status_code, self.text = data, status, json.dumps(data) if not isinstance(data, str) else data

    def json(self):
        return self._d


class Referencias(unittest.TestCase):
    def setUp(self):
        self.refs = refs()

    def test_ignora_oversized(self):
        self.assertNotIn(99.0, [i.precio("NM") for i in self.refs["sol ring"]])

    def test_numero_elige_impresion_exacta(self):
        r = b.evaluar(self.refs["warrior's resolve"], "Warrior's Resolve [FDN - 301]", False, "NM", "FDN", "301")
        self.assertEqual(r.usd, 12.0)
        self.assertTrue(r.exacta)
        self.assertIn("cardkingdom.com/mtg/foundations-variants", r.ck_url)
        sin_num = b.evaluar(self.refs["warrior's resolve"], "Warrior's Resolve [FDN]", False, "NM")
        self.assertEqual(sin_num.usd, 0.3)   # sin número: la más barata de la edición

    def test_sin_edicion_usa_la_mas_barata(self):
        r = b.evaluar(self.refs["sol ring"], "Sol Ring", False, "NM")
        self.assertEqual(r.usd, 1.5)
        self.assertFalse(r.exacta)

    def test_acabado_desconocido_usa_el_mas_barato(self):
        r = b.evaluar(self.refs[b.normalizar("Kalemne, Disciple of Iroas")], "Kalemne [C15]", None, "NM")
        self.assertEqual(r.usd, 5.0)

    def test_condicion(self):
        r = b.evaluar(self.refs["sol ring"], "Sol Ring [MRD]", False, "LP")
        self.assertEqual(r.usd, 24.0)

    def test_nombre_de_edicion_entre_corchetes(self):
        r = b.evaluar(self.refs["sol ring"], "Sol Ring [Mirrodin]", False, "NM")
        self.assertEqual(r.usd, 30.0)


class Clasificacion(unittest.TestCase):
    def setUp(self):
        self.refs = refs()

    def carta(self, nombre, texto, foil, precio, cond="NM", codigo=None, numero=None):
        ref = b.evaluar(self.refs[b.normalizar(nombre)], texto, foil, cond, codigo, numero)
        return b.Carta("T", texto, nombre, precio, ref, foil, "EN", cond, "https://x", "k")

    def test_oferta_segura(self):
        c = self.carta("Warrior's Resolve", "Warrior's Resolve [FDN - 301]", False, 3000, codigo="FDN", numero="301")
        k = b.clasificar(c, CFG, DOLAR)
        self.assertEqual(k["seccion"], "revisar")  # la edición más barata vale 0.30: solo es barata contra su edición
        self.assertTrue(any("edición más barata" in m for m in k["motivos"]))

    def test_oferta_contra_minimo(self):
        c = self.carta("Charix, the Raging Isle", "Charix (foil) (ZNR)", True, 4000, codigo="ZNR", numero="49")
        k = b.clasificar(c, CFG, DOLAR)
        self.assertEqual(k["seccion"], "oferta")
        self.assertEqual(k["venta"], 12000)
        self.assertEqual(k["ganancia"], round(12000 / 1.19 - 120 - 4000))

    def test_posible_promo(self):
        # foil de Dominaria a $500 parece 69% bajo CK... pero existe el prerelease foil de US$40
        c = self.carta("Llanowar Elves", "Llanowar Elves [DOM] Foil", True, 500)
        self.assertIsNone(b.clasificar(c, CFG, DOLAR))  # referencia 2.0*800 = 1600 < 5000: no aparece
        c = self.carta("Sol Ring", "Sol Ring [MRD]", None, 6000)
        k = b.clasificar(c, CFG, DOLAR)
        self.assertEqual(k["seccion"], "revisar")

    def test_promo_marcada(self):
        imps = [b.Impresion({"xyz"}, "set x", True, {"nm": 20.0}, numero="1"),
                b.Impresion({"pxyz"}, "promotional", True, {"nm": 5.0}, promo=True)]
        ref = b.evaluar(imps, "Carta [XYZ]", True, "NM")
        c = b.Carta("T", "Carta [XYZ]", "Carta", 8000, ref, True, "EN", "NM", "https://x", "k")
        k = b.clasificar(c, {**CFG, "ocultar_sin_ganancia": False}, DOLAR)
        self.assertEqual(k["seccion"], "revisar")
        self.assertTrue(any("promocional" in m for m in k["motivos"]))

    def test_sin_ganancia_se_oculta(self):
        imps = [b.Impresion({"xyz"}, "set x", True, {"nm": 30.0}, numero="1"),
                b.Impresion({"pxyz"}, "promotional", True, {"nm": 6.0}, promo=True)]
        ref = b.evaluar(imps, "Carta [XYZ]", True, "NM")
        c = b.Carta("T", "Carta [XYZ]", "Carta", 12000, ref, True, "EN", "NM", "https://x", "k")
        self.assertIsNone(b.clasificar(c, CFG, DOLAR))   # vale US$6 como promo: se pierde plata
        self.assertIsNotNone(b.clasificar(c, {**CFG, "ocultar_sin_ganancia": False}, DOLAR))

    def test_precio_sospechoso(self):
        c = self.carta("Kalemne, Disciple of Iroas", "Kalemne [C15] Non-Foil", False, 600)
        k = b.clasificar(c, CFG, DOLAR)
        self.assertEqual(k["seccion"], "revisar")
        self.assertTrue(any("error de la tienda" in m for m in k["motivos"]))

    def test_no_barata_no_aparece(self):
        c = self.carta("Sol Ring", "Sol Ring [MRD]", False, 20000)
        self.assertIsNone(b.clasificar(c, CFG, DOLAR))


class Lectores(unittest.TestCase):
    def setUp(self):
        self.refs = refs()
        b.esperar = lambda s: None

    def test_shopify(self):
        pag1 = {"products": [
            {"title": "Sol Ring [MRD]", "handle": "sol-ring-mrd", "product_type": "MTG Single", "tags": ["Foil"],
             "variants": [{"id": 1, "title": "Near Mint", "price": "6000", "available": True, "sku": "MRD-NF-1"},
                          {"id": 2, "title": "Near Mint Foil", "price": "9000", "available": True, "sku": "MRD-FO-1"},
                          {"id": 3, "title": "Lightly Played", "price": "100", "available": False, "sku": ""}]},
            {"title": "Pokemon Pikachu", "handle": "p", "product_type": "Pokemon Single", "tags": [], "variants": []},
            {"title": "Sol Ring Token", "handle": "t", "product_type": "MTG Single", "tags": [], "variants": []},
        ]}

        def falso(metodo, url, **kw):
            if url.endswith("robots.txt"):
                return R("User-agent: *\nDisallow: /cart", 200)
            return R(pag1 if kw["params"]["page"] == 1 else {"products": []})
        est = b.EstadoTienda("T", "shopify", "https://t.cl")
        with mock.patch.object(b, "pedir", falso):
            cartas = b.leer_shopify({"nombre": "T", "url": "https://t.cl", "filtro": ["mtg single"]}, CFG, self.refs, est)
        self.assertEqual(est.singles, 1)
        self.assertEqual([(c.foil, c.precio, c.ref.usd) for c in cartas], [(False, 6000, 30.0), (True, 9000, 30.0)])
        self.assertIn("variant=1", cartas[0].url)

    def test_shopify_corte_queda_marcado(self):
        def falso(metodo, url, **kw):
            if url.endswith("robots.txt"):
                return R("", 404)
            return R({"products": [{"title": "x", "handle": "x", "product_type": "mtg single", "tags": [], "variants": []}]}) \
                if kw["params"]["page"] == 1 else None
        est = b.EstadoTienda("T", "shopify", "https://t.cl")
        with mock.patch.object(b, "pedir", falso):
            b.leer_shopify({"nombre": "T", "url": "https://t.cl", "filtro": ["mtg single"]}, CFG, self.refs, est)
        self.assertEqual(est.estado, "incompleta")
        self.assertIn("página 2", est.nota)

    def test_robots_bloquea(self):
        def falso(metodo, url, **kw):
            return R("User-agent: *\nDisallow: /", 200)
        est = b.EstadoTienda("T", "shopify", "https://t.cl")
        with mock.patch.object(b, "pedir", falso):
            self.assertEqual(b.leer_shopify({"nombre": "T", "url": "https://t.cl"}, CFG, self.refs, est), [])
        self.assertEqual(est.estado, "bloqueada")

    def test_woocommerce(self):
        cats = [{"id": 10, "name": "Singles MTG", "parent": 0}, {"id": 11, "name": "Mirrodin", "parent": 10},
                {"id": 20, "name": "Pokemon", "parent": 0}]
        prods = [{"id": 5, "name": "Sol Ring &#8211; NM", "is_in_stock": True, "permalink": "https://w.cl/p/5",
                  "prices": {"price": "500000", "currency_minor_unit": 2},
                  "attributes": [{"name": "Edición Magic", "terms": [{"name": "Mirrodin"}]},
                                 {"name": "Foil", "terms": [{"name": "Foil"}, {"name": "No Foil"}]},
                                 {"name": "Idioma", "terms": [{"name": "Inglés"}]}],
                  "categories": [{"name": "Mirrodin"}]}]
        pedidas = []

        def falso(metodo, url, **kw):
            pedidas.append((url, kw.get("params")))
            if url.endswith("robots.txt"):
                return R("", 404)
            if url.endswith("/categories"):
                return R(cats if kw["params"]["page"] == 1 else [])
            return R(prods if kw["params"]["page"] == 1 else [])
        est = b.EstadoTienda("W", "woocommerce", "https://w.cl")
        with mock.patch.object(b, "pedir", falso):
            cartas = b.leer_woocommerce({"nombre": "W", "url": "https://w.cl", "filtro": ["single"]}, CFG, self.refs, est)
        self.assertEqual(len(cartas), 1)
        c = cartas[0]
        self.assertEqual((c.precio, c.foil, c.idioma, c.ref.usd, c.ref.exacta), (5000, None, "EN", 30.0, True))
        self.assertEqual([p for u, p in pedidas if u.endswith("/products")][0]["category"], "10,11")

    def test_jumpseller(self):
        lote = [{"product": {"id": 7, "name": "Charix, the Raging Isle (foil) | Inglés | NM | ZNR", "sku": "ZNR49FENNM",
                             "price": 4000.0, "stock_available": True, "brand": "Magic: The Gathering",
                             "permalink": "charix-the-raging-isle-znr-49-foil-en-nm",
                             "url": "https://j.cl/charix-the-raging-isle-znr-49-foil-en-nm"}},
                {"product": {"id": 8, "name": "Sol Ring | Español | EX | C21", "sku": "C21263NESEX",
                             "price": 900.0, "stock_available": True, "brand": "",
                             "permalink": "sol-ring-c21-263-es-ex", "url": "https://j.cl/sol-ring-c21-263-es-ex"}},
                {"product": {"id": 9, "name": "Booster Pack | EN | NM | ZNR", "sku": "X", "price": 1, "stock_available": True}},
                {"product": {"id": 10, "name": "Pikachu | EN | NM | SV1", "sku": "SV11NENNM", "price": 1,
                             "stock_available": True, "brand": "Pokemon"}},
                {"product": {"id": 11, "name": "Sol Ring | EN | NM | C21", "sku": "C21263NENNM", "price": 1,
                             "stock_available": False}}]
        llamadas = []

        def mcp(base, herramienta, args):
            llamadas.append(args)
            return lote if args["page"] == 1 else []
        est = b.EstadoTienda("J", "jumpseller", "https://j.cl")
        with mock.patch.object(b, "_mcp", mcp), mock.patch.object(b, "permitido_por_robots", lambda *a: True):
            cartas = b.leer_jumpseller({"nombre": "J", "url": "https://j.cl"}, CFG, self.refs, est)
        self.assertEqual(est.singles, 2)
        self.assertEqual(est.paginas, 1)
        ch, sr = cartas
        self.assertEqual((ch.foil, ch.idioma, ch.condicion, ch.ref.usd, ch.ref.exacta), (True, "EN", "NM", 15.0, True))
        self.assertEqual((sr.foil, sr.idioma, sr.condicion, round(sr.ref.usd, 2)), (False, "ES", "LP", 1.2))
        self.assertEqual(llamadas[0], {"page": 1, "limit": 100})

    def test_jumpseller_mcp_formato(self):
        respuesta = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": json.dumps([{"product": {"id": 1}}])}]}}
        with mock.patch.object(b, "pedir", lambda *a, **k: R(respuesta)):
            self.assertEqual(b._mcp("https://j.cl", "list_products", {"page": 1}), [{"product": {"id": 1}}])
        with mock.patch.object(b, "pedir", lambda *a, **k: R({"result": {"isError": True, "content": []}})):
            self.assertIsNone(b._mcp("https://j.cl", "list_products", {"page": 1}))

    def test_interpretar_jumpseller_launch_foil(self):
        info = b.interpretar_jumpseller({"name": "Licia, Sanguine Tribune (Launch foil) | Español | NM | C17",
                                         "sku": "C1740FESNM", "permalink": "licia-sanguine-tribune-c17-40-foil-es-nm"})
        self.assertEqual((info["nombre"], info["foil"], info["numero"], info["idioma"]),
                         ("Licia, Sanguine Tribune", True, "40", "ES"))


class WooMuchasCategorias(unittest.TestCase):
    def test_lista_larga_usa_solo_la_madre(self):
        b.esperar = lambda s: None
        cats = [{"id": 386, "name": "MTG", "parent": 0}] + [{"id": 1000 + i, "name": f"Set {i}", "parent": 386} for i in range(360)]
        pedidas = []

        def falso(metodo, url, **kw):
            if url.endswith("robots.txt"):
                return R("", 404)
            if url.endswith("/categories"):
                return R(cats if kw["params"]["page"] == 1 else [])
            pedidas.append(kw["params"]["category"])
            return R([])
        est = b.EstadoTienda("O", "woocommerce", "https://o.cl")
        with mock.patch.object(b, "pedir", falso):
            b.leer_woocommerce({"nombre": "O", "url": "https://o.cl", "categorias": [386]}, CFG, refs(), est)
        self.assertEqual(pedidas, ["386"])


class WooCategoriasFallan(unittest.TestCase):
    def test_nota_clara(self):
        b.esperar = lambda s: None

        def falso(metodo, url, **kw):
            return R("", 404) if url.endswith("robots.txt") else R({}, 503)
        est = b.EstadoTienda("W", "woocommerce", "https://w.cl")
        with mock.patch.object(b, "pedir", falso):
            b.leer_woocommerce({"nombre": "W", "url": "https://w.cl", "filtro": ["single"]}, CFG, refs(), est)
        self.assertEqual(est.estado, "error")
        self.assertIn("HTTP 503", est.nota)


class FoilPorNombre(unittest.TestCase):
    """Cartas cuyo nombre contiene 'surge' o 'etched' no son foil (OnPlay, dic 2026)."""

    def test_nombres(self):
        self.assertIsNone(b.detectar_foil("Primal Surge", "Primal Surge"))
        self.assertIsNone(b.detectar_foil("Scythe of the Wretched", "Scythe of the Wretched"))
        self.assertIsNone(b.detectar_foil("Etched Champion", "Etched Champion"))
        self.assertTrue(b.detectar_foil("Death Is Irrelevant (Foil)", "Death Is Irrelevant"))
        self.assertTrue(b.detectar_foil("Sol Ring [Surge Foil]", "Sol Ring"))
        self.assertTrue(b.detectar_foil("Sol Ring (Foil Etched)", "Sol Ring"))

    def test_onplay_sku(self):
        b.esperar = lambda s: None
        r = refs()
        prods = [{"id": 1, "name": "Sol Ring", "sku": "MRD-274-NM-EN", "is_in_stock": True,
                  "permalink": "https://o.cl/1", "prices": {"price": "9000", "currency_minor_unit": 0},
                  "attributes": [{"name": "Estado", "terms": [{"name": "NM"}]},
                                 {"name": "Idioma", "terms": [{"name": "Inglés"}]}],
                  "categories": [{"name": "Mirrodin"}]},
                 {"id": 2, "name": "Sol Ring (Foil)", "sku": "C21-263-NM-EN-F", "is_in_stock": True,
                  "permalink": "https://o.cl/2", "prices": {"price": "2000", "currency_minor_unit": 0},
                  "attributes": [], "categories": [{"name": "Commander 2021"}]}]

        def falso(metodo, url, **kw):
            if url.endswith("robots.txt"):
                return R("", 404)
            if url.endswith("/categories"):
                return R([{"id": 386, "name": "MTG", "parent": 0}] if kw["params"]["page"] == 1 else [])
            return R(prods if kw["params"]["page"] == 1 else [])
        est = b.EstadoTienda("O", "woocommerce", "https://o.cl")
        with mock.patch.object(b, "pedir", falso):
            cartas = b.leer_woocommerce({"nombre": "O", "url": "https://o.cl", "categorias": [386]}, CFG, r, est)
        self.assertEqual([(c.foil, c.ref.usd) for c in cartas], [(False, 30.0), (True, 4.0)])


class FormatosReales(unittest.TestCase):
    """Filas copiadas de Cartas La Fortaleza, Game Quest y Chronomagic (dic 2026)."""
    CASOS = [
        ("Deathcap Cultivator (Launch foil) | Español | NM | PSOI", "PSOI202sFESNM",
         "deathcap-cultivator-psoi-202s-foil-es-nm", ("Deathcap Cultivator", True, "202s", "ES", "NM")),
        ("Goblin Chariot (foil) | Español | NM | 8ED", "8ED188★FESNM",
         "goblin-chariot-8ed-188%E2%98%85-foil-es-nm", ("Goblin Chariot", True, "188", "ES", "NM")),
        ("Chromatic Sphere | Español | VG | MRD", "MRD151NESNM", "chromatic-sphere-mrd-151-es-nm",
         ("Chromatic Sphere", False, "151", "ES", "MP")),
        ("Kumano Faces Kakkazan // Etching of Kumano | JP | NM | NEO", "NEO152NJPNM",
         "kumano-faces-kakkazan-etching-of-kumano-neo-152-jp-nm",
         ("Kumano Faces Kakkazan // Etching of Kumano", False, "152", "JA", "NM")),
        ("Force of Savagery | Inglés | NM | PLST", "PLSTFUT-126NENNM", "force-of-savagery-plst-fut-126-en-nm",
         ("Force of Savagery", False, None, "EN", "NM")),
    ]

    def test_filas(self):
        for nombre, sku, perm, esperado in self.CASOS:
            i = b.interpretar_jumpseller({"name": nombre, "sku": sku, "permalink": perm})
            self.assertEqual((i["nombre"], i["foil"], i["numero"], i["idioma"], i["condicion"]), esperado, nombre)


class Historial(unittest.TestCase):
    def test_nueva_y_bajo(self):
        ahora = datetime(2026, 12, 25, 12, tzinfo=timezone.utc)
        h = b.actualizar_historial({}, {"a": 5000}, ahora - timedelta(hours=30))
        h = b.actualizar_historial(h, {"a": 4000, "b": 100}, ahora)
        self.assertEqual(h["a"]["antes"], 5000)
        self.assertEqual(b.bajo_de(h["a"], 4000), 5000)
        self.assertIsNone(b.bajo_de(h["b"], 100))
        h = b.actualizar_historial(h, {"b": 100}, ahora)
        self.assertNotIn("a", h)


class Pagina(unittest.TestCase):
    def test_genera_html_valido(self):
        r = refs()
        ref = b.evaluar(r[b.normalizar("Charix, the Raging Isle")], "Charix (ZNR)", True, "NM", "ZNR", "49")
        c = b.Carta("Tienda </script>", "t", "Charix, the Raging Isle", 4000, ref, True, "EN", "NM", "https://x", "k")
        ahora = datetime.now(timezone.utc)
        filas = b.armar_filas([c], CFG, DOLAR, {}, ahora)
        self.assertTrue(filas[0]["nueva"])
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(b, "PAGINA", Path(d)):
                b.ESTADOS[:] = [b.EstadoTienda("T", "shopify", "https://t.cl", "ok", 10, 1)]
                b.generar_pagina(filas, DOLAR, CFG, ahora)
                html = (Path(d) / "index.html").read_text()
                datos = json.loads((Path(d) / "ofertas.json").read_text())
        self.assertNotIn("__DATOS__", html)
        self.assertEqual(html.count("</script>"), 1)   # el nombre con </script> quedó escapado
        self.assertEqual(datos["ofertas"][0]["seccion"], "oferta")
        self.assertIn("set=znr", datos["ofertas"][0]["img"])


if __name__ == "__main__":
    unittest.main()
