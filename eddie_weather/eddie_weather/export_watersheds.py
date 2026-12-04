"""Write the twin's watersheds as the layer Robin's AOI module reads (EPSG:2169 GeoPackage).

The AOI module takes its "watersheds_gauged" area from the file named by
``AOI_WATERSHEDS_GAUGED_PATH`` (until 2026-12-02 this was "watersheds" / ``AOI_WATERSHEDS_PATH``,
which now holds the river's own sub-catchments from the national layer einzugsgebiete.gpkg);
without it, it uses a 5 km band around the reach and marks the result "degraded". This file
gives it the gauge sub-catchments, from the same table the weather module computes with, so the
AOI and the weather use the same areas. Since 2026-12-02 "precipitation" is bound to
"watersheds" (the official layer, as the buildings; eddie_aoi.resolver.BINDINGS); the gauge
sections stay a variant the AOI builds per reach, for the river model.

Run inside the worker, then copy the file next to the other source layers:

    docker compose exec celery_worker /venv/bin/python -m eddie_weather.export_watersheds /tmp/eddie_weather_watersheds.gpkg
    docker compose cp celery_worker:/tmp/eddie_weather_watersheds.gpkg src/static/geo/eddie_weather_watersheds.gpkg

and set AOI_WATERSHEDS_GAUGED_PATH=/app/src/static/geo/eddie_weather_watersheds.gpkg for the backend
and the worker (agree it with Robin: it is his module's setting).
"""

from __future__ import annotations

import sys
from typing import Optional, Sequence

from eddie_weather import pipeline


def main(argv: Optional[Sequence[str]] = None) -> int:
    from eddie.digitaltwin import setup_environment  # pylint: disable=import-outside-toplevel

    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        raise SystemExit(__doc__)
    with setup_environment.get_database().connect() as conn:
        count = pipeline.export_watersheds(conn, args[0])
    print(f"{count} watersheds written to {args[0]} (EPSG:2169, layer 'watersheds')")
    return count


if __name__ == "__main__":
    main()
