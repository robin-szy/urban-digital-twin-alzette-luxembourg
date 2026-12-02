import unicodedata
import numpy as np
import geopandas as gpd
import pandas as pd

def is_housing(building_type):
    """Residential or unknown type: population belongs there, not in a workplace.

    "non-residential" contains "residential", so the non-residential test comes first. A
    blank or missing type counts as housing: a missing type is no evidence of a workplace,
    and dropping those buildings would lose the residents they house.
    """
    kind = pd.Series(building_type).fillna("").astype(str).str.strip().str.lower()
    return ~kind.str.contains("non-residential")


def commune_key(name):
    # Commune name without case, accents or punctuation: "Pétange" -> "petange"
    decomposed = unicodedata.normalize("NFKD", str(name))
    return "".join(character for character in decomposed.lower() if character.isalnum())

def calculate_population_and_heights(raw_buildings, commune_gdf, population_df, height_gpkg, target_crs):
    # Lowercase column names across datasets
    commune_gdf.columns = commune_gdf.columns.str.strip().str.lower()
    population_df.columns = population_df.columns.str.strip().str.lower()
    raw_buildings.columns = raw_buildings.columns.str.strip().str.lower()
    height_gpkg.columns = height_gpkg.columns.str.strip().str.lower()

    # Standardize Commune Identifiers
    def standardize_commune_id(df, name):
        possible_keys = ["lau2", "la_id", "commune_code", "id_commune", "id"]
        for key in possible_keys:
            if key in df.columns:
                if key != "lau2":
                    df = df.rename(columns={key: "lau2"})
                return df
        raise KeyError(f"Could not find a valid commune identifier column in {name}.")

    commune_gdf = standardize_commune_id(commune_gdf, "LIMADM_COMMUNES.shp")

    commune_gdf["lau2"] = commune_gdf["lau2"].astype(str).str.strip().str.zfill(4)

    # Join population by commune name: the RNPP COMMUNE_CODE is a different numbering from LAU2
    commune_gdf["commune_key"] = commune_gdf["commune"].map(commune_key)
    population_df["commune_key"] = population_df["commune_nom"].map(commune_key)

    # Prepare Building Geometries & Extract Physical Heights
    buildings = raw_buildings.explode(index_parts=False).reset_index(drop=True)

    buildings = buildings.to_crs(target_crs)
    buildings["geometry"] = buildings.geometry.force_2d() if hasattr(buildings.geometry, 'force_2d') else buildings.geometry
    buildings["footprint_m2"] = buildings.geometry.area

    # Spatial Join with LU00.gpkg
    height_gpkg_clean = height_gpkg.drop(columns=['index_right', 'index_left'], errors='ignore')
    buildings_in_gpkg_crs = buildings.to_crs(height_gpkg.crs)
    buildings_in_gpkg_crs["geometry"] = buildings_in_gpkg_crs.geometry.centroid

    merged_heights = gpd.sjoin_nearest(
        buildings_in_gpkg_crs,
        height_gpkg_clean[['height', 'floors', 'type', 'geometry']],
        how="left",
        max_distance=30,
        distance_col="dist_to_building_m"
    )
    merged_heights = merged_heights[~merged_heights.index.duplicated(keep='first')]

    buildings["ext_height"] = merged_heights["height"]
    buildings["floors"] = merged_heights["floors"]
    buildings["building_type"] = merged_heights["type"]

    # Fallback Height Logic
    def determine_final_height(row):
        if pd.notna(row["ext_height"]) and row["ext_height"] > 0:
            return row["ext_height"]
        area = row["footprint_m2"]
        if area < 60:
            return 5.0
        elif area < 180:
            return 9.0
        elif area < 400:
            return 12.0
        else:
            return 18.0

    buildings["final_height_m"] = buildings.apply(determine_final_height, axis=1)
    buildings["volume_m3"] = buildings["footprint_m2"] * buildings["final_height_m"]

    # Aggregate Commune Population Data
    pop_columns = [col for col in ["femmes_mineures", "hommes_mineurs", "femmes_majeures", "hommes_majeurs"] if col in population_df.columns]
    if pop_columns:
        population_df["population"] = population_df[pop_columns].sum(axis=1)

    communes_with_pop = commune_gdf.merge(population_df, on="commune_key", how="left").to_crs(target_crs)

    centroids = buildings.copy()
    centroids["geometry"] = centroids.geometry.centroid

    buildings_joined = gpd.sjoin(
        centroids,
        communes_with_pop,
        how="inner",
        predicate="intersects"
    )

    buildings_joined["geometry"] = buildings.loc[buildings_joined.index, "geometry"]

    # Dasymetric Population Disaggregation by Building Volume, over the housing stock only:
    # a commune's residents are spread over its residential buildings, never over its
    # commercial or industrial ones. Non-residential buildings get 0, so the commune's total
    # stays on the houses that actually hold it.
    commune_totals = (
        buildings_joined[is_housing(buildings_joined["building_type"]).to_numpy()]
        .groupby("lau2")["volume_m3"]
        .sum()
        .reset_index(name="total_commune_volume_m3")
    )

    buildings_joined = buildings_joined.merge(commune_totals, on="lau2", how="left")
    housing_volume = pd.to_numeric(buildings_joined["total_commune_volume_m3"],
                                   errors="coerce").to_numpy(dtype="float64")
    volume = pd.to_numeric(buildings_joined["volume_m3"], errors="coerce").to_numpy(dtype="float64")

    # A commune with no housing at all has nothing to divide by: its rows stay at 0.
    weight = np.zeros(len(buildings_joined), dtype="float64")
    keep = is_housing(buildings_joined["building_type"]).to_numpy() & (housing_volume > 0)
    weight[keep] = volume[keep] / housing_volume[keep]
    buildings_joined["vol_weight"] = weight
    buildings_joined["est_population"] = buildings_joined["vol_weight"] * buildings_joined["population"]

    without_housing = sorted(set(buildings_joined["lau2"]) - set(commune_totals["lau2"]))
    if without_housing:
        print(f" -> WARNING: no housing in commune(s) {', '.join(without_housing)}: "
              f"their population is not assigned to any building.")

    # Extract Coordinates
    buildings_joined["x_coord_2169"] = buildings_joined.geometry.centroid.x
    buildings_joined["y_coord_2169"] = buildings_joined.geometry.centroid.y

    centroids_wgs84 = buildings_joined.geometry.centroid.to_crs(epsg=4326)
    buildings_joined["longitude"] = centroids_wgs84.x
    buildings_joined["latitude"] = centroids_wgs84.y

    return buildings_joined