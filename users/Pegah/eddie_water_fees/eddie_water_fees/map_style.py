"""Colour the fee map layer by each building's fee (2026-12-02, user request).

``input_layers:building_population_4326`` is the layer the panel's *Water fees (model
result)* tick puts on the map. It is a flat WMS raster of the same footprints the 3D
buildings draw, and GeoServer's default style painted every one of them grey with a black
outline - so nothing on it depended on the model, and the tick looked broken.

This module gives that layer a style of its own: green for the cheapest buildings, red for
the dearest, on ``water_fees_total_eur`` (the five scenarios summed per building, see
``tasks.COLUMNS``), and no outline at all. The class breaks are the quantiles of the view's
positive values, so they follow whatever the last run computed; the style is rewritten at the
end of every run, and the layer keeps it as its default style.
"""
from __future__ import annotations

import urllib.parse

import requests
import sqlalchemy as sa
from eddie.config import EnvVariable
from eddie.geoserver.geoserver_common import get_geoserver_url

STYLE_NAME = "eddie_water_fees_total"
COLUMN = "water_fees_total_eur"
VIEW = "building_population_4326"
LAYER = f"input_layers:{VIEW}"

# One colour per class, cheapest first: green, light green, yellow, orange, red.
COLOURS = ("#1a9850", "#91cf60", "#fee08b", "#fc8d59", "#d73027")
NO_FEE_COLOUR = "#bdbdbd"  # buildings without a fee (or not computed yet)
OPACITY = 0.85
TIMEOUT_S = 20


def _money(value: float) -> str:
    return f"{value:,.0f}" if abs(value) >= 10 else f"{value:,.2f}"


def class_breaks(conn: sa.Connection) -> list[float]:
    """The four quantile breaks (20/40/60/80 %) of the view's positive per-building totals.

    Quantiles rather than fixed euro limits because a reach mixes a few euros of
    consumption with thousands of euros of quality charge; the ramp then always spans the
    buildings that are actually on screen.
    """
    row = conn.execute(
        sa.text(
            f'SELECT percentile_cont(ARRAY[0.2,0.4,0.6,0.8]) WITHIN GROUP (ORDER BY "{COLUMN}") '
            f'FROM "{VIEW}" WHERE "{COLUMN}" > 0'
        )
    ).scalar()
    if row is None:
        return []
    breaks: list[float] = []
    for value in row:
        if value is None:
            return []
        rounded = round(float(value), 2)
        if not breaks or rounded > breaks[-1]:  # ties collapse into the class below
            breaks.append(rounded)
    return breaks


def _range_filter(low: float, high: float | None) -> str:
    parts = [
        f"<ogc:PropertyIsGreaterThan><ogc:PropertyName>{COLUMN}</ogc:PropertyName>"
        f"<ogc:Literal>{low}</ogc:Literal></ogc:PropertyIsGreaterThan>"
    ]
    if high is not None:
        parts.append(
            f"<ogc:PropertyIsLessThanOrEqualTo><ogc:PropertyName>{COLUMN}</ogc:PropertyName>"
            f"<ogc:Literal>{high}</ogc:Literal></ogc:PropertyIsLessThanOrEqualTo>"
        )
    if len(parts) == 1:
        return f"<ogc:Filter>{parts[0]}</ogc:Filter>"
    return f"<ogc:Filter><ogc:And>{''.join(parts)}</ogc:And></ogc:Filter>"


def _no_fee_filter() -> str:
    return (
        "<ogc:Filter><ogc:Or>"
        f"<ogc:PropertyIsNull><ogc:PropertyName>{COLUMN}</ogc:PropertyName></ogc:PropertyIsNull>"
        f"<ogc:PropertyIsLessThanOrEqualTo><ogc:PropertyName>{COLUMN}</ogc:PropertyName>"
        "<ogc:Literal>0</ogc:Literal></ogc:PropertyIsLessThanOrEqualTo>"
        "</ogc:Or></ogc:Filter>"
    )


def _rule(title: str, filter_xml: str, colour: str) -> str:
    # No <Stroke>: the black outline every footprint used to have is gone (user request).
    return (
        "\n        <Rule>"
        f"\n          <Title>{title}</Title>"
        f"\n          {filter_xml}"
        "\n          <PolygonSymbolizer>"
        f"\n            <Fill><CssParameter name=\"fill\">{colour}</CssParameter>"
        f"<CssParameter name=\"fill-opacity\">{OPACITY}</CssParameter></Fill>"
        "\n          </PolygonSymbolizer>"
        "\n        </Rule>"
    )


def sld(breaks: list[float]) -> str:
    """The SLD: a grey class for no fee, then one class per break, green to red."""
    rules = [_rule("no fee (or not computed)", _no_fee_filter(), NO_FEE_COLOUR)]
    low = 0.0
    for index, high in enumerate(breaks):
        rules.append(_rule(f"{_money(low)} \u2013 {_money(high)} \u20ac",
                           _range_filter(low, high), COLOURS[index % len(COLOURS)]))
        low = high
    rules.append(_rule(f"over {_money(low)} \u20ac", _range_filter(low, None), COLOURS[-1]))
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<StyledLayerDescriptor version="1.0.0"'
        ' xmlns="http://www.opengis.net/sld" xmlns:ogc="http://www.opengis.net/ogc"'
        ' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'
        ' xsi:schemaLocation="http://www.opengis.net/sld'
        ' http://schemas.opengis.net/sld/1.0.0/StyledLayerDescriptor.xsd">'
        "\n  <NamedLayer>"
        f"\n    <Name>{VIEW}</Name>"
        "\n    <UserStyle>"
        f"\n      <Name>{STYLE_NAME}</Name>"
        "\n      <Title>Water fees per building (five scenarios)</Title>"
        f"\n      <Abstract>Euro of the five scenarios on each building, green = cheapest, "
        f"red = dearest, grey = no fee. Breaks: {', '.join(_money(b) for b in breaks)}.</Abstract>"
        "\n      <FeatureTypeStyle>"
        f"{''.join(rules)}"
        "\n      </FeatureTypeStyle>"
        "\n    </UserStyle>"
        "\n  </NamedLayer>"
        "\n</StyledLayerDescriptor>\n"
    )


def _check(response, what: str) -> None:
    if response.status_code >= 400:
        raise RuntimeError(f"GeoServer refused {what}: HTTP {response.status_code} {response.text[:300]}")


def apply(engine: sa.Engine) -> dict:
    """Write the style into GeoServer and make it the layer's default style.

    Raises on a GeoServer refusal; tasks.compute_water_fees catches that and keeps the
    result (the columns are already written, and the old style still draws something).
    """
    with engine.connect() as conn:
        breaks = class_breaks(conn)
    if not breaks:
        return {"status": "skipped", "reason": f"no positive {COLUMN} in {VIEW}"}

    rest = get_geoserver_url()  # .../geoserver/rest, docker-internal
    auth = (EnvVariable.GEOSERVER_ADMIN_NAME, EnvVariable.GEOSERVER_ADMIN_PASSWORD)
    style = sld(breaks)
    name = urllib.parse.quote(STYLE_NAME, safe="")
    with requests.Session() as session:
        session.auth = auth
        exists = session.get(f"{rest}/styles/{name}.json", timeout=TIMEOUT_S).status_code == 200
        if not exists:
            _check(
                session.post(
                    f"{rest}/styles",
                    headers={"Content-type": "text/xml"},
                    data=f"<style><name>{STYLE_NAME}</name><filename>{STYLE_NAME}.sld</filename></style>",
                    timeout=TIMEOUT_S,
                ),
                f"the style {STYLE_NAME}",
            )
        _check(
            session.put(
                f"{rest}/styles/{name}",
                headers={"Content-type": "application/vnd.ogc.sld+xml"},
                data=style.encode("utf-8"),
                timeout=TIMEOUT_S,
            ),
            f"the SLD of {STYLE_NAME}",
        )
        _check(
            session.put(
                f"{rest}/layers/{urllib.parse.quote(LAYER, safe='')}",
                headers={"Content-type": "text/xml"},
                data=f"<layer><defaultStyle><name>{STYLE_NAME}</name></defaultStyle></layer>",
                timeout=TIMEOUT_S,
            ),
            f"the default style of {LAYER}",
        )
    return {
        "status": "created" if not exists else "updated",
        "style": STYLE_NAME,
        "layer": LAYER,
        "column": COLUMN,
        "breaks_eur": breaks,
        "classes": len(breaks) + 2,
    }
