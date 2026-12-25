# Buscador de ofertas MTG (Chile)

Revisa el stock de singles de Magic en tiendas chilenas cada ~2 horas y publica una página con las
cartas que están muy baratas comparadas con Card Kingdom:

**https://thestackcl-crypto.github.io/mtg-ofertas/**

## Cómo funciona

1. Descarga (una vez al día) la lista de precios pública de Card Kingdom, con precio por condición.
2. Lee el stock de cada tienda de `config.yaml`, respetando su `robots.txt`:
   - Shopify: `/products.json`
   - WooCommerce: `/wp-json/wc/store/v1/products`
   - Jumpseller: el acceso público para programas `/api/mcp`
3. Compara cada carta con la misma edición, número de colección, acabado (foil o normal) y condición en
   Card Kingdom, pasada a pesos con el "dólar CK" (`dolar_ck`).
4. Arma la página, con tres pestañas:
   - **Ofertas**: baratas incluso contra la edición más barata que existe de esa carta.
   - **Para revisar**: solo parecen baratas, y cada una dice por qué (posible foil promocional,
     precio sospechosamente bajo, o hay reimpresiones más baratas).
   - **Tiendas**: cuántas cartas se leyeron en cada tienda y si alguna falló.
5. Para cada carta calcula la **ganancia estimada** si se revende en The Stack: precio CK × dólar de
   venta, redondeado a la decena, menos IVA, PPM, comisión de pago y el precio de compra (sección
   `reventa` de `config.yaml`).

Las cartas que aparecieron en las últimas 24 horas se marcan **Nueva**, y las que la tienda rebajó
desde que aparecieron se marcan **Bajó**. El historial se guarda en `state/historial.json`.

## Archivos

- `buscar_ofertas.py`: el buscador.
- `plantilla.html`: el diseño de la página.
- `config.yaml`: tiendas, umbrales y datos de reventa.
- `tests/`: pruebas que se corren antes de cada búsqueda. Si fallan, no se publica nada.
- `.github/workflows/ofertas.yml`: la tarea programada de GitHub Actions.

## Cambiar la configuración (`config.yaml`)

| Opción | Qué hace |
|---|---|
| `descuento_minimo` | Qué tan barata debe estar (0.40 = 40% bajo Card Kingdom) |
| `referencia_minima_clp` | Ignora cartas cuya referencia vale menos que esto |
| `dolar_ck` | Pesos por dólar de Card Kingdom (por defecto 800) |
| `precio_sospechoso_por_dolar` | Bajo esto, la carta va a "Para revisar" por posible error de precio |
| `reventa.comision_pago` | Comisión del medio de pago al vender (0.03 = 3%) |
| `tiendas` | Agregar o sacar tiendas |

Para correrlo a mano: pestaña **Actions** → **Buscar ofertas MTG** → **Run workflow**.

## Limitaciones

- GitHub a veces se salta corridas programadas cuando tiene mucha carga.
- Card Kingdom publica precios de cartas en inglés. Las cartas en otros idiomas suelen venderse más
  baratas, así que la ganancia estimada para ellas es optimista.
- Si una tienda no dice la edición o el acabado, se compara contra la versión más barata. Con eso
  hay menos falsas alarmas, aunque se puede perder alguna oferta.
- scry.cl no se revisa porque su sitio pide no ser leído por programas. Algunas tiendas bloquean la
  lectura automática o no tienen un catálogo público (están listadas al final de `config.yaml`).
