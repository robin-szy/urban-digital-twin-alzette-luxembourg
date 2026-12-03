"""The weather's map layers in GeoServer: four time layers, with their colours, set up in code.

EDDIE's own helper (``eddie.geoserver.create_datastore_layer``) cannot give a layer a time
dimension, reads the whole table to find its extent, and every layer of its workspaces is
listed in Terria's automatic catalogue. The old precipitation layer's time dimension and
colours were therefore set by hand in GeoServer, and a new installation loses them. The
weather layers are set up here instead, from the code, each time the worker starts:

* in their own workspace, ``weather``, so they appear only where the twin chooses to show them;
* ``weather_rain_map``: the measured rain on the fixed 1 km cells (stations, IDW), per hour;
* ``weather_rain_areas``: the twin's rain of each sub-catchment per hour (measured, else
  model, else forecast; the ``quality`` attribute says which), 2002 to a week ahead;
* ``weather_rain_map_aoi`` and ``weather_rain_areas_aoi`` (2026-12-02): the same two cut to the
  area of interest, filtered on ``area_key``: what the twin shows.

Times are UTC, each hour labelled by its start, served as a regular hourly interval with
nearest match, so the capabilities stay small and any time picks its hour.

Terria keeps only the first 10,000 times of a layer (its ``maxRefreshIntervals``): the
sub-catchments' hours since 2002 are far more, so Terria would stop in February 2003. The twin
therefore hands Terria, for a day, GeoServer's own description of the layers with the time
dimension narrowed to that day's hours (:func:`day_capabilities`, served by the blueprint as
the items' ``getCapabilitiesUrl``); the maps themselves still come from GeoServer.

Uses only the GeoServer REST API through ``session`` (``requests`` or a stand-in in the
tests); no ``eddie`` import.
"""

from __future__ import annotations

import re
import urllib.parse
from typing import Dict, Tuple

import pandas as pd

from eddie_weather import db

WORKSPACE = "weather"
# Extent of the layers (lon/lat), with a margin around the Alzette basin: it reaches west of
# Arlon (the Attert, about 5.7 E) and south into France (about 49.4 N). Terria draws nothing
# outside a layer's declared extent, so the margin is generous.
BBOX: Tuple[float, float, float, float] = (5.5, 49.2, 6.7, 50.3)
HOUR_MS = 3_600_000

# Hourly rain classes: lower bound (mm in the hour), name, colour. The bounds 2.5, 10 and 50 mm/h
# are the WMO's intensity classes (Guide to Instruments and Methods of Observation, WMO-No. 8,
# Vol. I, Chapter 14, Annex: slight, moderate, heavy, violent; the annex itself suggests
# "extreme" rather than "violent"). The WMO classes are for the intensity over 3 minutes; an
# hour's total is the hour's mean intensity, so a short burst inside the hour is shown lower.
# "Very light" splits off the bottom of "light", where most hours of a Luxembourg year fall.
# Colours as on weather radar maps (blue, green, yellow, red), which read on the satellite image.
# Under 0.1 mm: dry, nearly transparent but still there, so a click on a dry place says 0.0 mm
# instead of "no data".
RAIN_CLASSES = ((0.1, "Very light", "#7fd3ff"), (0.5, "Light", "#2f8fff"), (2.5, "Moderate", "#25b34b"),
                (10.0, "Heavy", "#ffc800"), (50.0, "Extreme", "#e8173b"))
DRY_MM = 0.1
DRY_OPACITY = 0.03  # GeoServer answers a click only where its style paints something

LAYERS: Dict[str, Dict[str, str]] = {
    db.RAIN_MAP_VIEW: {
        "title": "Measured precipitation, 1 km (ASTA stations, IDW)",
        "abstract": "Hourly precipitation (mm, rain and snow as water) from the ASTA stations, "
                    "IDW p=1, up to 5 stations within 15 km, at least 3. Time: UTC, start of the hour.",
        "style": "eddie_weather_rain_map",
    },
    db.RAIN_AREAS_VIEW: {
        "title": "Precipitation per sub-catchment (measured, model or forecast)",
        "abstract": "Hourly precipitation (mm) of each Alzette sub-catchment: measured where the "
                    "stations cover it, else ERA5, else ICON. Attribute quality says which. "
                    "Time: UTC, start of the hour.",
        "style": "eddie_weather_rain_areas",
    },
    # 2026-12-02 (Lagloire): the same two, cut to the area of interest (filter area_key = '...').
    db.RAIN_MAP_AOI_VIEW: {
        "title": "Measured precipitation, 1 km, in the area of interest",
        "abstract": "As weather_rain_map, cut to an area of interest (Robin's AOI: the official "
                    "watersheds along the section and 500 m along the river). Filter on area_key.",
        "style": "eddie_weather_rain_map",
    },
    db.RAIN_AREAS_AOI_VIEW: {
        "title": "Precipitation per sub-catchment, in the area of interest",
        "abstract": "As weather_rain_areas, cut to an area of interest: each part takes the rain of "
                    "its sub-catchment. Filter on area_key.",
        "style": "eddie_weather_rain_areas",
    },
}


def style_sld(name: str, fill_opacity: float, outline: bool) -> str:
    """An SLD colouring polygons by their ``rain_mm`` (mm in the hour), with words in the legend."""
    stroke = ("<Stroke><CssParameter name=\"stroke\">#ffffff</CssParameter>"
              "<CssParameter name=\"stroke-width\">1</CssParameter></Stroke>") if outline else ""

    def between(lower, upper) -> str:
        above = f"""
              <ogc:PropertyIsGreaterThanOrEqualTo>
                <ogc:PropertyName>rain_mm</ogc:PropertyName><ogc:Literal>{lower}</ogc:Literal>
              </ogc:PropertyIsGreaterThanOrEqualTo>"""
        if upper is None:
            return above
        return f"""
            <ogc:And>{above}
              <ogc:PropertyIsLessThan>
                <ogc:PropertyName>rain_mm</ogc:PropertyName><ogc:Literal>{upper}</ogc:Literal>
              </ogc:PropertyIsLessThan>
            </ogc:And>"""

    def rule(title: str, condition: str, colour: str, opacity: float) -> str:
        return f"""
        <Rule>
          <Title>{title}</Title>
          <ogc:Filter>{condition}
          </ogc:Filter>
          <PolygonSymbolizer>
            <Fill><CssParameter name="fill">{colour}</CssParameter>
              <CssParameter name="fill-opacity">{opacity}</CssParameter></Fill>{stroke}
          </PolygonSymbolizer>
        </Rule>"""

    dry = f"""
            <ogc:PropertyIsLessThan>
              <ogc:PropertyName>rain_mm</ogc:PropertyName><ogc:Literal>{DRY_MM}</ogc:Literal>
            </ogc:PropertyIsLessThan>"""
    rules = [rule(f"Dry (under {DRY_MM:g} mm/h)", dry, "#ffffff", DRY_OPACITY)]
    uppers = [lower for lower, _, _ in RAIN_CLASSES[1:]] + [None]
    for (lower, word, colour), upper in zip(RAIN_CLASSES, uppers):
        span = f"{lower:g} mm/h or more" if upper is None else f"{lower:g} to {upper:g} mm/h"
        rules.append(rule(f"{word} ({span})", between(lower, upper), colour, fill_opacity))
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<StyledLayerDescriptor version="1.0.0" xmlns="http://www.opengis.net/sld"
    xmlns:ogc="http://www.opengis.net/ogc" xmlns:xlink="http://www.w3.org/1999/xlink"
    xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
    xsi:schemaLocation="http://www.opengis.net/sld http://schemas.opengis.net/sld/1.0.0/StyledLayerDescriptor.xsd">
  <NamedLayer>
    <Name>{name}</Name>
    <UserStyle>
      <Title>Rain and snow in the hour (mm of water)</Title>
      <FeatureTypeStyle>{"".join(rules)}
      </FeatureTypeStyle>
    </UserStyle>
  </NamedLayer>
</StyledLayerDescriptor>
"""


STYLES: Dict[str, str] = {
    "eddie_weather_rain_map": style_sld("eddie_weather_rain_map", 0.8, outline=False),
    "eddie_weather_rain_areas": style_sld("eddie_weather_rain_areas", 0.55, outline=True),
}


def time_dimension_xml(attribute: str = "time_utc") -> str:
    """GeoServer's time dimension: hourly, UTC, nearest match, the latest time by default."""
    return f"""<metadata>
      <entry key="time">
        <dimensionInfo>
          <enabled>true</enabled>
          <attribute>{attribute}</attribute>
          <presentation>DISCRETE_INTERVAL</presentation>
          <resolution>{HOUR_MS}</resolution>
          <units>ISO8601</units>
          <defaultValue><strategy>MAXIMUM</strategy></defaultValue>
          <nearestMatchEnabled>true</nearestMatchEnabled>
        </dimensionInfo>
      </entry>
    </metadata>"""


def feature_type_xml(layer: str) -> str:
    info = LAYERS[layer]
    west, south, east, north = BBOX
    box = f"<minx>{west}</minx><maxx>{east}</maxx><miny>{south}</miny><maxy>{north}</maxy>"
    return f"""<featureType>
    <name>{layer}</name>
    <nativeName>{layer}</nativeName>
    <title>{info["title"]}</title>
    <abstract>{info["abstract"]}</abstract>
    <srs>EPSG:4326</srs>
    <projectionPolicy>FORCE_DECLARED</projectionPolicy>
    <nativeBoundingBox>{box}<crs>EPSG:4326</crs></nativeBoundingBox>
    <latLonBoundingBox>{box}<crs>EPSG:4326</crs></latLonBoundingBox>
    {time_dimension_xml()}
  </featureType>"""


def _q(name: str) -> str:
    return urllib.parse.quote(name, safe="")


def _check(response, what: str) -> None:
    if response.status_code >= 400:
        raise RuntimeError(f"GeoServer refused {what}: HTTP {response.status_code} {response.text[:300]}")


XML = {"Content-type": "text/xml"}


def put_style(session, rest_url: str, auth, name: str, sld: str) -> str:
    """Create the style if missing, then (re)write its SLD. Returns created or updated."""
    exists = session.get(f"{rest_url}/styles/{_q(name)}.json", auth=auth).status_code == 200
    if not exists:
        _check(session.post(f"{rest_url}/styles", auth=auth, headers=XML,
                            data=f"<style><name>{name}</name><filename>{name}.sld</filename></style>"),
               f"the style {name}")
    _check(session.put(f"{rest_url}/styles/{_q(name)}", auth=auth,
                       headers={"Content-type": "application/vnd.ogc.sld+xml"}, data=sld.encode("utf-8")),
           f"the SLD of {name}")
    return "updated" if exists else "created"


def publish(session, rest_url: str, auth, store: str) -> Dict[str, str]:
    """Publish (or bring up to date) the weather layers, their time dimension and colours.

    The workspace and the PostGIS store must exist (``tasks.publish_layers`` creates them with
    EDDIE's helpers). Safe to run again: an existing layer gets the current settings.
    """
    report = {name: put_style(session, rest_url, auth, name, sld) for name, sld in STYLES.items()}
    base = f"{rest_url}/workspaces/{WORKSPACE}/datastores/{_q(store)}/featuretypes"
    for layer, info in LAYERS.items():
        body = feature_type_xml(layer)
        exists = session.get(f"{base}/{layer}.json", auth=auth).status_code == 200
        if exists:
            _check(session.put(f"{base}/{layer}", auth=auth, headers=XML, data=body), f"the layer {layer}")
        else:
            _check(session.post(base, auth=auth, headers=XML, data=body), f"the layer {layer}")
        _check(session.put(f"{rest_url}/layers/{_q(f'{WORKSPACE}:{layer}')}", auth=auth, headers=XML,
                           data=f"<layer><defaultStyle><name>{info['style']}</name></defaultStyle></layer>"),
               f"the style of {layer}")
        report[layer] = "updated" if exists else "created"
    return report


# The time dimension of a layer in a capabilities document: <Dimension name="time">values</Dimension>
# (WMS 1.3.0) or <Extent name="time">values</Extent> (WMS 1.1.1; its <Dimension .../> is empty).
_TIME_VALUES = re.compile(r'(<(Dimension|Extent)\b[^>]*?\bname="time"[^>]*?(?<!/)>)(.*?)(</\2>)', re.S | re.I)


def _iso(time: pd.Timestamp) -> str:
    return pd.Timestamp(time).tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%S.000Z")


def day_capabilities(xml: str, start, end, internal_base: str = "", public_base: str = "") -> str:
    """GeoServer's capabilities with every layer's time narrowed to the hours [start, end).

    The hours become one hourly interval (start/last hour/PT1H) and the default time the first
    hour; GeoServer's addresses as seen from the backend (``internal_base``) become the ones the
    browser reaches (``public_base``). Nothing else is changed.
    """
    first, last = pd.Timestamp(start), pd.Timestamp(end) - pd.Timedelta(hours=1)
    values = f"{_iso(first)}/{_iso(last)}/PT1H"

    def narrow(match: "re.Match") -> str:
        opening = re.sub(r'\bdefault="[^"]*"', f'default="{_iso(first)}"', match.group(1))
        return f"{opening}{values}{match.group(4)}"

    out = _TIME_VALUES.sub(narrow, xml)
    if internal_base and public_base and internal_base != public_base:
        out = out.replace(internal_base.rstrip("/"), public_base.rstrip("/"))
    return out


# An empty time dimension element (WMS 1.1.1 declares <Dimension name="time" .../> beside its Extent).
_EMPTY_TIME = re.compile(r'<Dimension\b[^>]*?\bname="time"[^>]*?/>\s*', re.I)


def latest_capabilities(xml: str, internal_base: str = "", public_base: str = "") -> str:
    """GeoServer's capabilities without the layers' time dimension.

    Terria then shows a layer as it is now: GeoServer answers a map request without a time with
    the layer's default time, the latest hour (see :func:`time_dimension_xml`). For the 1 km map,
    whose hours are measured ones only, that is the newest station hour.
    """
    out = _EMPTY_TIME.sub("", _TIME_VALUES.sub("", xml))
    if internal_base and public_base and internal_base != public_base:
        out = out.replace(internal_base.rstrip("/"), public_base.rstrip("/"))
    return out
