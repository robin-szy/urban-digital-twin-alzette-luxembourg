# -*- coding: utf-8 -*-
"""Flask blueprint for the EDDIE 3D buildings plugin."""

from datetime import datetime, timezone
from http.client import BAD_REQUEST, NOT_FOUND

from flask import Blueprint, Response, jsonify, request, url_for


blueprint = Blueprint(
    "eddie_buildings",
    __name__,
)


@blueprint.route(
    "/buildings-3d.czml",
    methods=["GET"],
)
def buildings_3d_czml():
    """
    Building footprints along the Alzette, extruded by their height, as CZML.

    Optional
    --------
    height_m  Height in metres of the buildings without height data
              (default: BUILDING_HEIGHT_M environment variable, 10 m).
    Water levels, the same arguments as /water-surface.czml (stage_cm, pfaffenthal_cm,
    hesperange_cm, livange_cm, date, start / end, transition_s): buildings turn orange where
    the water touches their footprint and red where it covers it, following the levels over time.
    scenario  hq10, hq100 or hqextreme: the same colours against that official flood extent.
    fees      any value: colour the buildings by their water fee instead (green = cheapest, red
              = dearest, from building_population.water_fees_total_eur). 2026-12-02, user request.
    """
    # pylint: disable=import-outside-toplevel
    from eddie_buildings import buildings_3d
    from eddie_water_level.blueprint import NoWaterData, water_levels

    args = request.args
    try:
        height_m = float(args.get("height_m", buildings_3d.BUILDING_HEIGHT_M))
        levels = None
        if "scenario" in args:
            if args["scenario"] not in buildings_3d.SCENARIOS:
                raise ValueError(f"Unknown flood scenario {args['scenario']!r}; use hq10, hq100 or hqextreme.")
            levels = {"times": [datetime.now(timezone.utc)], "wse": {}, "keyframe_scenarios": [args["scenario"]]}
        elif any(key in args for key in ("stage_cm", "pfaffenthal_cm", "date", "start")):
            levels = water_levels(args)
        fees = None
        if "fees" in args:  # 2026-12-02 (user request): the water-fee colours, not the flood ones
            totals = buildings_3d.fee_totals()
            fees = {"totals": totals, "breaks": buildings_3d.fee_breaks(totals)}
        czml = buildings_3d.build_czml(height_m, levels, fees)
    except NoWaterData as exc:
        return jsonify({"status": "no_data", "message": str(exc)}), NOT_FOUND
    except ValueError as exc:
        return jsonify({"status": "error", "message": str(exc)}), BAD_REQUEST
    except FileNotFoundError as exc:
        return jsonify({"status": "error", "message": str(exc)}), NOT_FOUND

    return jsonify(czml)


@blueprint.route(
    "/place-names/<kind>.czml",
    methods=["GET"],
)
def place_names_czml(kind):
    """
    Place names in the river corridor as small 3D points, as CZML: /place-names/streets.czml
    (one point per street) or /place-names/other.czml (rivers, places, landmarks).
    """
    # pylint: disable=import-outside-toplevel
    from eddie_buildings import place_names

    try:
        return jsonify(place_names.build_czml(kind))
    except ValueError as exc:
        return jsonify({"status": "error", "message": str(exc)}), BAD_REQUEST
    except FileNotFoundError as exc:
        return jsonify({"status": "error", "message": str(exc)}), NOT_FOUND


@blueprint.route(
    "/place-names/legend.json",
    methods=["GET"],
)
def place_names_legend():
    """
    The POI legend: each category of the place name points with its label, colour (the mapping the
    points are drawn with, place_names.CATEGORY_RGBA) and layer ("streets" or "other").
    """
    # pylint: disable=import-outside-toplevel
    from eddie_buildings import place_names

    return jsonify({"status": "success", "categories": place_names.legend()})


@blueprint.route(
    "/secondary-rivers.czml",
    methods=["GET"],
)
def secondary_rivers_czml():
    """
    Secondary rivers and streams of the current reach (official AGE network), as CZML: yellow lines
    clamped to the terrain with name labels. Display only. 404 when the data file is missing.
    """
    # pylint: disable=import-outside-toplevel
    from eddie_buildings import secondary_rivers

    try:
        return jsonify(secondary_rivers.build_czml())
    except FileNotFoundError as exc:
        return jsonify({"status": "error", "message": str(exc)}), NOT_FOUND


def _tree_reach(reach, scope, version):
    """Checks a trees URL's reach, scope and version: None when they are not the current ones."""
    # pylint: disable=import-outside-toplevel
    from eddie_buildings import trees

    if not trees.available() or scope not in trees.SCOPES:
        return None
    current_reach, current_version = trees.current(scope)
    if str(current_reach) != reach or current_version != version:
        return None
    return current_reach


@blueprint.route(
    "/trees.json",
    methods=["GET"],
)
def trees_current():
    """
    The trees of the current reach: availability, readiness and the URL of their 3D Tiles tileset
    (ACT LiDAR 2024 trees). ?scope=aoi (default: the AOI) or all (the rectangle around it, "ignore
    the AOI"); see eddie_buildings.trees. 404 when the data file is missing.
    """
    # pylint: disable=import-outside-toplevel
    from eddie_buildings import trees

    if not trees.available():
        return jsonify({"status": "no_data", "available": False,
                        "message": f"Trees not found: {trees.TREES_GPKG} (see data/README.md)"}), NOT_FOUND
    scope = request.args.get("scope", "aoi")
    if scope not in trees.SCOPES:
        return jsonify({"status": "error", "message": f"scope must be one of {', '.join(trees.SCOPES)}"}), BAD_REQUEST
    reach, version = trees.current(scope)
    prepared = trees.is_prepared(reach, scope)
    if not prepared:
        trees.prepare(reach, scope)
    return jsonify({"status": "success", "available": True, "reach_id": reach, "scope": scope, "ready": prepared,
                    "area_km2": round(trees.area(reach, scope).area / 1e6, 1),
                    "url": url_for("eddie_buildings.trees_tileset", reach=str(reach), scope=scope, version=version,
                                   _external=True)})


@blueprint.route(
    "/trees/<reach>/<scope>/<version>/tileset.json",
    methods=["GET"],
)
def trees_tileset(reach, scope, version):
    """3D Tiles tileset of the trees of a reach (see eddie_buildings.trees); waits for the first build."""
    # pylint: disable=import-outside-toplevel
    from eddie_buildings import trees

    key = _tree_reach(reach, scope, version)
    if key is None:
        return jsonify({"status": "error", "message": "Unknown or outdated trees tileset"}), NOT_FOUND
    if not trees.prepare(key, scope, wait=True):
        return jsonify({"status": "error", "message": "The trees could not be prepared"}), NOT_FOUND
    response = jsonify(trees.tileset(key, scope))
    response.headers["Cache-Control"] = "public, max-age=86400"  # the version in the URL changes with the data
    return response


@blueprint.route(
    "/trees/<reach>/<scope>/<version>/<int:level>/<int:col>/<int:row>.glb",
    methods=["GET"],
)
def trees_tile(reach, scope, version, level, col, row):
    """One tile (glTF binary, GPU-instanced trees) of a reach's trees tileset."""
    # pylint: disable=import-outside-toplevel
    from eddie_buildings import trees

    key = _tree_reach(reach, scope, version)
    if key is None or level not in (0, 1, 2) or not trees.prepare(key, scope, wait=True):
        return jsonify({"status": "error", "message": "Unknown or outdated trees tile"}), NOT_FOUND
    response = Response(trees.tile(key, scope, version, level, col, row), mimetype="model/gltf-binary")
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response


@blueprint.route(
    "/flood-report/<scenario>.<extension>",
    methods=["GET"],
)
def flood_report(scenario, extension):
    """
    Report of a flood scenario: /flood-report/hq100.html (printable page), .csv or .json
    (hq10, hq100 or hqextreme).

    Total flooded area, affected buildings and their footprint area, in total and per municipality.
    """
    # pylint: disable=import-outside-toplevel
    from eddie_buildings import flood_report as report_module

    if extension not in ("html", "csv", "json"):
        return jsonify({"status": "error", "message": "Use .html, .csv or .json."}), NOT_FOUND
    try:
        report = report_module.scenario_report(scenario.lower())
    except ValueError as exc:
        return jsonify({"status": "error", "message": str(exc)}), BAD_REQUEST
    except FileNotFoundError as exc:
        return jsonify({"status": "error", "message": str(exc)}), NOT_FOUND

    if extension == "json":
        return jsonify(report)
    if extension == "csv":
        return Response(
            report_module.report_csv(report),
            mimetype="text/csv",
            headers={"Content-Disposition": f"attachment; filename={report['scenario']}-flood-report.csv"},
        )
    csv_url = url_for("eddie_buildings.flood_report", scenario=report["scenario"], extension="csv")
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return Response(report_module.report_html(report, csv_url, generated), mimetype="text/html")
