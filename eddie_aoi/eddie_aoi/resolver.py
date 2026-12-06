"""Which area each dataset is processed against: the one place that decides it.

Every dataset is BOUND to an AOI variant here, in ``BINDINGS``. A module never
defines its own area (no table names, no distances, no km ranges in its code);
it asks ``resolve(conn, dataset)`` and gets the geometry for the CURRENT reach
together with what produced it. Changing a dataset's area is a one-line change
in ``BINDINGS`` and no edit inside the module.

Three roles of "the AOI" are kept apart (design, "Resolver"):

* fetch envelope - a RECTANGLE covering every variant of the reach, for sources
  that only accept bounds (``envelope``). Never a clip mask, never the
  denominator of a statistic.
* clip mask - what a dataset's stored rows are cut to: its bound variant.
* analysis domain - the one area a statistic is measured over: also its bound
  variant, and reported with the result (``Resolution.variant_key``).

``FOLLOWERS`` lists the modules that recompute automatically when a new reach
is selected (see ``eddie_aoi.tasks.build_aoi_reach``). A module may join only
once it resolves its area here AND any "already computed?" check it has matches
on the reach - otherwise it would skip work for the wrong area.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import sqlalchemy as sa
from shapely.geometry import box
from shapely.geometry.base import BaseGeometry

from eddie_aoi.current import current_reach
from eddie_aoi.errors import PreparationError
from eddie_aoi.reach import Reach
from eddie_aoi.store import ReachNotReady, get_or_build, read_cached
from eddie_aoi.variant_store import get_or_build_variant
from eddie_aoi.variants import VariantRegistry, dissolve, variant_key

#: Pseudo-variant: the rectangle around every other bound variant of the reach.
ENVELOPE = "envelope"


@dataclass(frozen=True)
class Binding:
    """The variant (and its parameters) a dataset is processed against."""

    variant: str
    params: dict = field(default_factory=dict)
    #: The layer a statistic of this dataset MEASURES, if any (task 8.4), e.g.
    #: "flood_footprint_hq100" for "share of the area flooded at HQ100". Such a dataset
    #: may not be bound to the variant derived from that same layer (see validate_binding).
    measures: str | None = None

    @property
    def key(self) -> str:
        return ENVELOPE if self.variant == ENVELOPE else variant_key(self.variant, self.params)


#: dataset -> its area. THE registry: nothing else in the project defines an AOI.
BINDINGS: dict[str, Binding] = {
    # 2026-12-02 (change aoi-alzette-watersheds): the building-level datasets moved from
    # the 500 m / 300 m corridors to "watersheds" with river_band_m=500: the river's own
    # sub-catchments along the reach, each whole, plus 500 m along the river on both banks
    # (so no bank is left out where a tributary's catchment reaches the river). They share
    # ONE area so every building with a result has a 3D footprint to click, and the counts
    # describe the same area.
    "building_population": Binding("watersheds", {"river_band_m": 500.0}),
    "buildings": Binding("watersheds", {"river_band_m": 500.0}),
    # The official flood zones drawn on the map, cut to the same area.
    "flood_zones": Binding("watersheds", {"river_band_m": 500.0}),
    "landcover": Binding("watersheds", {"river_band_m": 500.0}),
    "addresses": Binding("watersheds", {"river_band_m": 500.0}),
    "dem_publish": Binding("watersheds", {"river_band_m": 500.0}),
    # 2026-12-05 (user request): the 3D trees (eddie_buildings.trees, display only) follow the
    # buildings' area; eddie_buildings.trees adds 1 km around a variant that is not a watershed one,
    # and offers "all trees around it" (the rectangle around this area plus 1 km).
    "trees": Binding("watersheds", {"river_band_m": 500.0}),
    # The official HQextreme flood extent around the reach (approved by Devika, 2026-12-02;
    # was the 500 m corridor): damage can only occur where water can reach, and HQ10 and
    # HQ100 lie inside it. A building is assessed when it touches the extent (ST_Intersects
    # in eddie_base_data.query.read_in_aoi). No fallback: without the layer this fails.
    "flood_costs": Binding("hq_extreme"),
    # Replaces AOI_STATION_TOLERANCE_M = 1000.0 in eddie_water_level (task 10.2).
    "water_gauges": Binding("buffer", {"d": 1000.0}),
    # Lagloire, 2026-12-02: the rain is shown in the SAME area as the buildings (the official
    # watersheds along the reach + 500 m along the river), as the teacher asked: one area for
    # every module, the official layer, and nothing upstream (which reaches into France). Was
    # Binding("watersheds_gauged"), his gauge sections; that variant is still built and is what
    # the river model would use. Degrades to a 5 km buffer when the layer is absent.
    "precipitation": Binding("watersheds", {"river_band_m": 500.0}),
    # Not a computing module: water-level-control.js clips the drawn water to the
    # 500 m corridor (variant key corridor_500). Bound here so it is still built for
    # every reach now that no module computes over it (2026-12-02).
    "water_clip": Binding("corridor", {"half_width_m": 500.0}),
    # Terrain analysis needs the contributing area around the reach, so its BUILD
    # extent is the envelope; only what it publishes is clipped narrower.
    "dem_build": Binding(ENVELOPE),
}

#: dataset -> the Celery task that recomputes it for the current reach.
#: Sent, in this order, whenever a selection becomes the current reach.
FOLLOWERS: dict[str, str] = {
    "building_population": "eddie_building_population.tasks.compute_building_population",
    # Depths for the selected reach; the damage steps run once Devika's missing HQextreme
    # review files are on the host (until then reported as skipped, not failed).
    # 2026-11-26: first the newest earlier run of this reach is published from disk (seconds),
    # then the fresh recompute follows in THEN below and replaces it.
    "flood_costs": "eddie_flood_costs.tasks.load_cached_for_current_reach",
    # 2026-11-26 (tasks 9-10): the latest rain grid over the reach's watersheds area. Its
    # reuse checks match on reach, variant and degraded state (eddie_precip_interpolation/
    # aoi_scope.py), so it may follow. History is computed per reach only on request.
    # 2026-11-28 (Lagloire): the latest rain over the reach's watersheds now comes from
    # eddie_weather - the 30 ASTA stations, within the hour, on the same 1 km cells as its map
    # and sub-catchment values. The old module still runs (its live and history layers); to go
    # back, restore the line below.
    # "precipitation": "eddie_precip_interpolation.tasks.derive_precipitation",
    "precipitation": "eddie_weather.tasks.derive_precipitation",
}

#: follower dataset -> tasks that must run AFTER its follower task has finished, in order,
#: because they read what it wrote. They are chained (Celery), not sent alongside it.
#: A task whose plugin is not installed in this stack is skipped (see tasks.select_reach).
THEN: dict[str, tuple[str, ...]] = {
    # Pegah's five water-fee scenarios write extra columns onto the building_population rows.
    # Recomputing the population for a new reach replaces those rows, so the fees are NULL
    # there until her task runs again. Chained after the population task, it runs on the
    # newest scope (= the reach just selected) with her default settings (Robin, 2026-11-25).
    "building_population": ("eddie_water_fees.tasks.compute_water_fees",),
    # The cached flood result is shown first; the fresh run then replaces it (2026-11-26).
    "flood_costs": ("eddie_flood_costs.tasks.recompute_for_current_reach",),
}


@dataclass(frozen=True)
class Resolution:
    """A dataset's area for a reach, and exactly what produced it.

    ``variant_key`` is the REQUESTED key (e.g. ``corridor_500``, ``watersheds``);
    ``actual`` names what was really used. They differ only when ``degraded``.
    """

    dataset: str
    reach_id: str
    geometry: BaseGeometry
    requested: str
    actual: str
    variant_key: str
    degraded: bool
    degraded_reason: str | None
    is_fallback: bool


#: Lookup variant -> the layer it is cut from (task 8.4). A statistic measuring that layer
#: cannot use the variant as its domain: the proportion would be 1 by construction.
VARIANT_SOURCE_LAYER: dict[str, str] = {
    "hq100": "flood_footprint_hq100",
    "hq_extreme": "flood_footprint_hqextreme",
}

#: Datasets whose computation depends on terrain AROUND the reach (contributing area,
#: hillslopes), so their build extent must be the envelope, never a narrower variant
#: (task 8.4; spec "Raster datasets separate build extent from publish extent").
NEEDS_SURROUNDING_TERRAIN: frozenset[str] = frozenset({"dem_build"})


def validate_binding(dataset: str, binding: Binding) -> None:
    """Refuse a binding that would make a statistic or a computation meaningless (task 8.4).

    * A dataset measuring a layer may not use the variant derived from that layer as its
      domain (flood footprint as its own denominator). Another dataset may use it.
    * A dataset depending on surrounding terrain may not have its build extent narrowed
      below the envelope.
    """
    source = VARIANT_SOURCE_LAYER.get(binding.variant)
    if source is not None and binding.measures == source:
        raise PreparationError(
            f"Invalid AOI binding for {dataset!r}: it measures {source!r} but would be measured "
            f"over the {binding.variant!r} variant cut from that same layer, so its share would "
            f"be 1 by construction. Bind it to an area not derived from what it measures."
        )
    if dataset in NEEDS_SURROUNDING_TERRAIN and binding.variant != ENVELOPE:
        raise PreparationError(
            f"Invalid AOI binding for {dataset!r}: its computation depends on terrain around the "
            f"reach, so its build extent must be the {ENVELOPE!r}, not {binding.key!r}. Clip "
            f"what it publishes with a separate publish binding instead."
        )


def validate_bindings(bindings: dict[str, Binding]) -> None:
    """validate_binding for a whole registry; raises on the first invalid entry."""
    for dataset, binding in bindings.items():
        validate_binding(dataset, binding)


# The registry is checked when the module loads, so an invalid binding fails at startup
# rather than producing a meaningless figure later.
validate_bindings(BINDINGS)


def binding_for(dataset: str) -> Binding:
    try:
        return BINDINGS[dataset]
    except KeyError:
        raise PreparationError(
            f"No AOI binding for dataset {dataset!r}. Registered datasets: "
            f"{sorted(BINDINGS)}. Add it to eddie_aoi.resolver.BINDINGS rather "
            f"than giving the module its own area."
        ) from None


def ensure_reach(
    conn: sa.Connection, reach_id: str, *, sources=None, is_fallback=False, env=None
) -> Reach:
    """The ready reach for an identifier.

    The fallback is built on demand (a fresh database has no reach yet); any
    other reach must already have been built by its selection.
    """
    cached = read_cached(conn, reach_id)
    if cached is not None and cached.is_ready:
        return cached.reach
    if cached is not None and not is_fallback:
        raise ReachNotReady(reach_id, cached.status, cached.error)
    if not is_fallback:
        raise PreparationError(f"Reach {reach_id} has not been built.")

    from pathlib import Path

    from eddie_aoi.builder import METHOD_MARKER_POLYLINE, METHOD_ROUTED, build_reach
    from eddie_aoi.config import fallback_reach_spec
    from eddie_aoi.store import set_pinned

    if sources is None:
        from eddie_aoi.tasks import configured_sources  # container only: imports Celery

        sources = configured_sources()
    # Same choice as eddie_aoi.tasks.default_method, without importing Celery.
    lines = sources.river_lines_path
    method = METHOD_ROUTED if lines and Path(lines).exists() else METHOD_MARKER_POLYLINE
    spec = fallback_reach_spec(env)
    reach = get_or_build(
        conn, spec.river, spec.km_start, spec.km_end,
        lambda: build_reach(sources, spec.river, spec.km_start, spec.km_end, method=method),
        current_source_sha256=sources.markers_sha256(),
    )
    set_pinned(conn, reach.reach_id, True)
    return reach


def _registry(registry: VariantRegistry | None) -> VariantRegistry:
    if registry is not None:
        return registry
    from eddie_aoi.tasks import configured_registry  # container only: imports Celery

    return configured_registry()


def envelope(conn: sa.Connection, reach: Reach, registry: VariantRegistry) -> tuple:
    """The fetch envelope: a rectangle around every bound variant of the reach.

    Returns ``(geometry, degraded, reasons)``; degraded when any variant inside
    it was a substitute. A rectangle on purpose - it is for bounds-only sources,
    so it must never be used as a clip mask or an analysis domain.
    """
    parts, reasons = [], []
    for binding in {b.key: b for b in BINDINGS.values() if b.variant != ENVELOPE}.values():
        cached = get_or_build_variant(conn, reach, registry, binding.variant, **binding.params)
        parts.append(cached.geometry)
        if cached.degraded:
            reasons.append(f"{cached.requested_variant}: {cached.degraded_reason}")
    return box(*dissolve(parts).bounds), bool(reasons), reasons


def resolve(
    conn: sa.Connection,
    dataset: str,
    reach_id: str | None = None,
    *,
    registry: VariantRegistry | None = None,
    sources=None,
    env: dict | None = None,
) -> Resolution:
    """A dataset's area for a reach - the CURRENT reach unless one is named."""
    binding = binding_for(dataset)
    is_fallback = False
    if reach_id is None:
        current = current_reach(conn, env)
        reach_id, is_fallback = current.reach_id, current.is_fallback
    reach = ensure_reach(conn, reach_id, sources=sources, is_fallback=is_fallback, env=env)
    registry = _registry(registry)

    if binding.variant == ENVELOPE:
        geometry, degraded, reasons = envelope(conn, reach, registry)
        return Resolution(
            dataset=dataset, reach_id=reach.reach_id, geometry=geometry,
            requested=ENVELOPE, actual=ENVELOPE, variant_key=ENVELOPE,
            degraded=degraded, degraded_reason="; ".join(reasons) or None,
            is_fallback=is_fallback,
        )

    cached = get_or_build_variant(conn, reach, registry, binding.variant, **binding.params)
    return Resolution(
        dataset=dataset,
        reach_id=reach.reach_id,
        geometry=cached.geometry,
        requested=cached.requested_variant,
        actual=cached.variant,
        variant_key=binding.key,
        degraded=cached.degraded,
        degraded_reason=cached.degraded_reason,
        is_fallback=is_fallback,
    )
