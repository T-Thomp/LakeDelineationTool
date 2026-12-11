"""
Merge lake-split subbasins and internal stream links into unified reservoir units.

Called by Delineation-Workflow.slurm after TauDEM Pass 3 and before
cleanGeofabric.py.

Problem being solved
--------------------
TauDEM Pass 3 delineates one subbasin per stream link (DN = LINKNO). When a
reservoir sits on a river, the network is fragmented: many short links and
small polygons lie inside or across the lake. This script collapses those
internal pieces into a single merged reservoir link and a single reservoir
catchment polygon per lake.

METHOD BREAKDOWN
----------------

A. POUR-POINT TO STREAM LINK MATCHING
   get_validated_node_connection()
     Snaps each inflow/outflow pour point to the nearest stream LINKNO by
     comparing distances to link endpoints inside a search buffer.

B. OUTLET SELECTION (when a lake has multiple outflows)
   build_outflow_candidates()          -> one candidate dict per outflow point
   filter_upstream_duplicate_outflows()  -> drop upstream exits on same branch
   select_winning_outflow_link()         -> override snap OR algorithmic rank
   rank_algorithmic_outflow()            -> gauge -> doutend -> strmOrder -> area

   Uses vector attributes only (no rasters). Ranking priority matches
   conditionLakes.py, but strmOrder replaces raster local_accum.

C. INTERNAL LINK IDENTIFICATION ("swallow" set)
   collect_internal_links()
     trace_downstream_links() from inflow pour points
     + geometry tests on stream segments intersecting the lake polygon
   Internal links are dissolved into one link per lake; their subbasins are
   unioned into one reservoir polygon.

D. STREAM TOPOLOGY REWIRING & HYDROMETRIC AGGREGATION
   dissolve() internal links by merged_ID (winning outlet LINKNO)
   StraightL is set afterward from the merged line's endpoints
   compute_lake_path_metrics() traces the longest inflow-to-outlet path through
     each lake and recalculates Length, strmDrop, StraightL, DOUTEND/START/MID,
     Slope, DSContArea (outlet value), and USContArea (outlet DS minus basin area)
   Rewire DSLINKNO so merged lake links drain to the link downstream of the winner

E. BASIN FABRIC ASSEMBLY
   Remove swallowed subbasin polygons; append new reservoir catchment polygons
   Merged basin/stream primary ID remains the winning outlet LINKNO (DN / LINKNO)
   export_shapefile() -> outputs/working/basins_merged.shp, streams_merged.shp

Inputs
------
  outputs/interim/taudem_pass3/final-delineated-watersheds.shp  (TauDEM Pass 3 basins)
  outputs/interim/taudem_pass3/final-delineated-streams.shp      (TauDEM Pass 3 streams)
  outputs/prep/lakes.shp                              (reservoir polygons)
  outputs/interim/taudem_pass3/snapped-outlets.shp        (lake in/outflow points)
  outputs/prep/gauges.shp
  outlet_overrides.csv (optional; shared with conditionLakes.py)

Outputs
-------
  outputs/working/basins_merged.shp   -> basins with lake units merged in
  outputs/working/streams_merged.shp  -> streams with internal lake links dissolved
"""

import argparse
import os
from pathlib import Path

import study_cli

if __name__ == "__main__":
    study_cli.apply_settings_arg()

import geopandas as gpd
import numpy as np
import pandas as pd
from shapely.geometry import MultiPolygon, Point

from utilities import (
    areas_m2,
    endpoint_lengths_m,
    has_lake_features,
    lengths_m,
    load_overrides,
    off_domain_boundary_outlet,
    point_distances_m,
    warn_no_lakes,
    wgs84_point_coords,
)
from pipeline_paths import (
    PATHS as PIPELINE_PATHS,
    LAKE_AREA_COLUMN,
    LAKE_ID_COLUMN,
    LAKE_TYPE_COLUMN,
    PREP_GAUGES,
    PREP_LAKES,
    PASS1_BASINS,
    PASS3_WATERSHEDS_TIF,
    SNAPPED_OUTLETS,
    WORKING,
    WORKING_BASINS_MERGED,
    WORKING_STREAMS_MERGED,
    ensure_output_dirs,
)

# ==============================================================================
# CONFIGURATION
# ==============================================================================
GAUGE_SEARCH_RADIUS = 750       # meters; max distance to count a gauge as "nearby"
MIN_INTERNAL_STREAM_LEN = 180   # meters; stream-lake overlap length that triggers swallow
OVERRIDES_CSV = "outlet_overrides.csv"
OUTPUT_DIR = str(WORKING)

PATHS = {
    "basins": PIPELINE_PATHS["pass3_basins"],
    "streams": PIPELINE_PATHS["pass3_streams"],
    "lakes": str(PREP_LAKES),
    "intersection": str(SNAPPED_OUTLETS),
    "gauges": str(PREP_GAUGES),
}


# ==============================================================================
# A. POUR-POINT TO STREAM LINK MATCHING
# ==============================================================================
def get_validated_node_connection(point_geom, streams_gdf, search_dist, mode="inflow"):
    """
    Snap a pour point to the nearest stream LINKNO at a lake junction.

    At each inflow/outflow point two links meet. Distances are measured to
    coords[-1] (d_start) and coords[0] (d_end). The link on the upstream side
    of the junction (potential_down) is returned for inflow; the link on the
    downstream side (potential_up) is returned for outflow.
    """
    candidates = streams_gdf[streams_gdf.intersects(point_geom.buffer(search_dist))].copy()
    if candidates.empty:
        return None

    def get_node_dists(row):
        coords = list(row.geometry.coords)
        return pd.Series(
            [point_geom.distance(Point(coords[-1])), point_geom.distance(Point(coords[0]))],
            index=["d_start", "d_end"],
        )

    dists = candidates.apply(get_node_dists, axis=1)
    candidates = pd.concat([candidates, dists], axis=1)

    potential_up = candidates.sort_values("d_end").iloc[0]
    potential_down = candidates.sort_values("d_start").iloc[0]

    return int(potential_down["LINKNO"]) if mode == "inflow" else int(potential_up["LINKNO"])


def parse_lake_id_column(intersection):
    """
    Extract numeric Hylak_id from snapped-outlets attribute table.

    pourPointsPass2.py names points 'Lake_<id>'; TauDEM may preserve that in
    the 'name' column. Falls back to an existing lake_id column if present.
    """
    if "name" in intersection.columns:
        return (
            intersection["name"]
            .str.extract(r"Lake_(\d+)")
            .astype(float)
            .fillna(-1)
            .astype(int)
        )
    return pd.to_numeric(intersection["lake_id"], errors="coerce").fillna(-1).astype(int)


def raster_cell_size(raster_path) -> float | None:
    """Cell width from a raster geotransform. None when the file cannot be opened."""
    if not raster_path or not os.path.exists(raster_path):
        return None
    from osgeo import gdal

    dataset = gdal.Open(str(raster_path))
    if dataset is None:
        return None
    transform = dataset.GetGeoTransform()
    dataset = None
    width = abs(float(transform[1]))
    return width if width > 0 else None


def estimate_search_buffer(basins, raster_path=None):
    """
    Pour-point search radius: 75% of the DEM cell size.

    The cell size is read from the Pass 3 watershed raster. If that file is
    missing, the smallest step between vertices on the first basin polygon is
    used instead.
    """
    dem_res = raster_cell_size(raster_path) if raster_path else None
    if dem_res is None:
        print(
            f"Warning: could not read cell size from {raster_path}; "
            "using the spacing of the first basin polygon."
        )
        coords = np.array(basins.geometry.iloc[0].exterior.coords)
        diffs = np.abs(np.diff(coords, axis=0))
        diffs = diffs[diffs > 0]
        dem_res = float(np.min(diffs)) if len(diffs) else 1.0
    return dem_res * 0.75


def _lake_type_value(lake_row) -> int:
    """Lake class from the study_settings type column. -1 when that column is absent."""
    if not LAKE_TYPE_COLUMN or LAKE_TYPE_COLUMN not in lake_row.index:
        return -1
    value = pd.to_numeric(lake_row[LAKE_TYPE_COLUMN], errors="coerce")
    if pd.isna(value):
        return 1
    return int(value)


# ==============================================================================
# B. OUTLET SELECTION
# ==============================================================================
def build_stream_lookup_tables(streams):
    """
    Pre-build dictionaries keyed by LINKNO for fast attribute lookups.

    Returns:
      link_to_dout        - DOUTEND: downstream distance to basin pour point
      link_to_accum       - DSContArea: downstream contributing area of the link
      link_to_downstream  - DSLINKNO: next link downstream in the network
      link_to_strmorder   - strmOrder: TauDEM stream order (local strength proxy)
    """
    by_link = streams.set_index("LINKNO")
    return (
        by_link["DOUTEND"].to_dict(),
        by_link["DSContArea"].to_dict(),
        by_link["DSLINKNO"].to_dict(),
        by_link["strmOrder"].to_dict(),
    )


def is_link_upstream_of(link_a, link_b, link_to_downstream):
    """
    Return True if link_a is upstream of link_b on the same stream branch.

    Walks the DSLINKNO chain from link_a until the basin outlet (-1) is reached.
    Used to eliminate upstream duplicate outflow candidates.
    """
    nxt = link_to_downstream.get(link_a, -1)
    while nxt not in (-1, 0):
        if nxt == link_b:
            return True
        nxt = link_to_downstream.get(nxt, -1)
    return False


def build_outflow_candidates(out_pts, streams, buffer_dist, link_to_dout, link_to_accum, link_to_strmorder, gauges):
    """
    Build one ranking candidate per lake outflow pour point.

    Each candidate is a dict with vector attributes used by the outlet picker:
      link_no     - stream link snapped to this outflow point
      point       - pour point geometry
      doutend     - link DOUTEND (prefer exits closer to basin edge)
      dscontarea  - link DSContArea (prefer larger catchments)
      strm_order  - link strmOrder (prefer higher-order / stronger streams)
      gauge_dist  - distance to nearest gauge within GAUGE_SEARCH_RADIUS
    """
    candidates = []
    gauge_lon = gauge_lat = gauge_index = None
    gauge_crs = None
    if gauges is not None and not gauges.empty:
        gauge_crs = gauges.crs or streams.crs
        gauge_lon, gauge_lat, gauge_index = wgs84_point_coords(gauges.geometry, gauge_crs)
    for _, row in out_pts.iterrows():
        point = row.geometry
        link_no = get_validated_node_connection(point, streams, buffer_dist, "outflow")
        if link_no is None:
            continue

        if gauge_lon is None:
            gauge_distances = pd.Series(dtype=float)
        else:
            gauge_distances = point_distances_m(gauge_lon, gauge_lat, gauge_index, point, gauge_crs)
        valid_gauges = gauge_distances[gauge_distances <= GAUGE_SEARCH_RADIUS]
        candidates.append({
            "link_no": link_no,
            "point": point,
            "doutend": link_to_dout.get(link_no, float("inf")),
            "dscontarea": link_to_accum.get(link_no, 0),
            "strm_order": link_to_strmorder.get(link_no, 0),
            "gauge_dist": valid_gauges.min() if not valid_gauges.empty else float("inf"),
        })
    return candidates


def filter_upstream_duplicate_outflows(candidates, link_to_downstream):
    """
    Remove upstream duplicate exits, keeping the furthest-downstream per branch.

    A candidate is dropped if another candidate:
      - is downstream of it on the same network (link_a flows into link_b), OR
      - shares the same link_no but has higher strm_order (tie-break)

    This mirrors conditionLakes.filter_upstream_duplicates(), but uses
    strmOrder instead of raster accumulation for same-link ties.
    """
    surviving = []
    for i, cand_a in enumerate(candidates):
        link_a = cand_a["link_no"]
        is_duplicate = False
        for j, cand_b in enumerate(candidates):
            if i == j:
                continue
            link_b = cand_b["link_no"]
            if link_a == -1 or link_b == -1:
                continue
            if is_link_upstream_of(link_a, link_b, link_to_downstream):
                is_duplicate = True
                break
            if link_a == link_b and cand_b["strm_order"] > cand_a["strm_order"]:
                is_duplicate = True
                break
        if not is_duplicate:
            surviving.append(cand_a)
    return surviving


def rank_algorithmic_outflow(candidates):
    """
    Pick the best outflow candidate by sorted vector ranking.

    Priority (lower sort key wins; negated fields mean higher value wins):
      1. gauge_dist   - prefer outflows nearest a stream gauge
      2. doutend      - prefer exits closest to the basin pour point
      3. strm_order   - prefer higher TauDEM stream order
      4. dscontarea   - prefer larger downstream contributing area
    """
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    return sorted(candidates, key=lambda x: (
        x["gauge_dist"],
        x["doutend"],
        -x["strm_order"],
        -x["dscontarea"],
    ))[0]


def select_winning_outflow_link(lake_id, surviving_candidates, overrides_gdf, cell_size):
    """
    Choose the single winning outlet LINKNO for a lake.

    Tier 1 - Manual override (outlet_overrides.csv):
      If the override coordinate falls within 3 DEM cells of a surviving
      candidate pour point, snap to that candidate's link.

    Tier 2 - Algorithmic ranking:
      If no override snap (or no override for this lake), call
      rank_algorithmic_outflow() on the surviving candidates.

    Returns the winning LINKNO, or None if no valid choice exists.
    """
    lake_override = overrides_gdf[overrides_gdf["lake_id"] == str(lake_id)]
    if not lake_override.empty:
        override_pt = lake_override.iloc[0].geometry
        snap_threshold = cell_size * 3.0
        nearby = sorted(
            (c for c in surviving_candidates if c["point"].distance(override_pt) <= snap_threshold),
            key=lambda c: c["point"].distance(override_pt),
        )
        if nearby:
            print(f"Lake {lake_id}: Override snapped to outflow link {nearby[0]['link_no']}.")
            return nearby[0]["link_no"]
        print(f"Lake {lake_id}: Override did not snap to an outflow candidate; using algorithmic selection.")

    chosen = rank_algorithmic_outflow(surviving_candidates)
    return None if chosen is None else chosen["link_no"]


# ==============================================================================
# C. INTERNAL LINK IDENTIFICATION
# ==============================================================================
def trace_downstream_links(start_link, down_map, stop_at):
    """
    Walk downstream from start_link, collecting every link in the chain.

    Stops when:
      - DSLINKNO is -1 (basin outlet)
      - the next link is already in stop_at (typically an outflow candidate link)
      - a cycle is detected

    Returns the set of link IDs traced.
    """
    collected = set()
    curr = start_link
    while curr and curr != -1 and curr not in collected:
        collected.add(curr)
        if curr in stop_at:
            break
        curr = down_map.get(curr, -1)
    return collected


def _first_exit(link, exit_ids, down_map):
    """Exit link this one drains to, or None if it reaches none of them."""
    seen = set()
    try:
        current = int(link)
    except (TypeError, ValueError):
        return None
    while current > 0 and current not in seen:
        if current in exit_ids:
            return current
        seen.add(current)
        nxt = down_map.get(current, -1)
        try:
            current = int(nxt)
        except (TypeError, ValueError):
            break
    return None


def _sections_as_multipolygon(basins, internal_links, exit_ids, down_map):
    """Merge each exit's traced basins, then keep those merges as separate parts."""
    parts = []
    for exit_id in sorted(exit_ids):
        section_ids = {
            link for link in internal_links
            if _first_exit(link, exit_ids, down_map) == exit_id
        }
        section_ids.add(exit_id)
        section = basins[basins["DN"].isin(section_ids)]
        if section.empty:
            continue
        parts.append(section.geometry.union_all())
    polygons = []
    for part in parts:
        if part is None or part.is_empty:
            continue
        if part.geom_type == "Polygon":
            polygons.append(part)
        elif part.geom_type == "MultiPolygon":
            polygons.extend(piece for piece in part.geoms if not piece.is_empty)
    if not polygons:
        return None
    if len(polygons) == 1:
        return polygons[0]
    return MultiPolygon(polygons)


def collect_internal_links(lake_geom, in_pts, raw_outflow_candidates, streams, buffer_dist, down_map, all_downstream_ids):
    """
    Identify all stream links that should be swallowed into the reservoir unit.

    Two complementary methods:

    METHOD 1 - Inflow tracing
      For each inflow pour point, snap to a link and trace downstream until
      an outflow candidate link is reached. All links on that path are internal.

    METHOD 2 - Geometric intersection
      For each stream segment intersecting the lake polygon, apply three tests:
        a) Midpoint of the segment lies inside the lake
        b) Overlap length with lake > MIN_INTERNAL_STREAM_LEN (180 m)
        c) Both segment endpoints lie inside the lake
      If any test passes (and the link is not a terminal network link), trace
      downstream from that segment until an outflow candidate is reached.

    Links in all_downstream_ids (links that are someone's DSLINKNO) are excluded
    from Method 2 to avoid swallowing the main downstream trunk incorrectly.
    """
    internal = set()

    # Method 1: trace from inflow pour points
    for _, pt_row in in_pts.iterrows():
        start = get_validated_node_connection(pt_row.geometry, streams, buffer_dist, "inflow")
        internal |= trace_downstream_links(start, down_map, raw_outflow_candidates)

    # Method 2: geometric intersection with lake polygon
    for _, row in streams[streams.intersects(lake_geom)].iterrows():
        sid = int(row["LINKNO"])
        overlap = row.geometry.intersection(lake_geom)
        overlap_len = (
            float(lengths_m([overlap], streams.crs).iloc[0]) if not overlap.is_empty else 0.0
        )
        mid_inside = lake_geom.contains(row.geometry.interpolate(0.5, normalized=True))
        coords = list(row.geometry.coords)
        both_tips_inside = lake_geom.contains(Point(coords[0])) and lake_geom.contains(Point(coords[-1]))
        should_swallow = mid_inside or (overlap_len > MIN_INTERNAL_STREAM_LEN) or both_tips_inside

        if sid in all_downstream_ids or sid in internal or not should_swallow:
            continue
        internal |= trace_downstream_links(sid, down_map, raw_outflow_candidates)

    return internal


# ==============================================================================
# D. STREAM TOPOLOGY REWIRING & HYDROMETRIC AGGREGATION
# ==============================================================================
def compute_lake_path_metrics(links, target_exit, streams_work, down_map, basin_area_m2=0.0):
    """
    Trace the longest inflow-to-outlet path through internal lake links and
    derive hydrometric attributes for the merged reservoir segment.

    For each inflow headwater (USLINKNO1 outside the internal set), walk
    downstream through internal links until the winning outlet or the set
    boundary. The path with the greatest summed Length wins; its metrics
    replace the dissolved link attributes:

      Length    - sum of segment lengths along the path
      strmDrop  - sum of segment strmDrop values
      DOUTEND   - minimum DOUTEND among path segments (most downstream point)
      DOUTSTART - DOUTEND + Length
      DOUTMID   - average of DOUTSTART and DOUTEND
      Slope     - strmDrop / Length (computed after assignment)
      DSContArea - winning outlet DSContArea
      USContArea - that value minus the merged basin area
    """
    internal_set = set(links)
    inflows = [
        link for link in links
        if streams_work.loc[streams_work["LINKNO"] == link, "USLINKNO1"].values[0] not in internal_set
    ]

    max_path_len = 0.0
    best_path_metrics = {
        "Length": 0.0,
        "strmDrop": 0.0,
        "DOUTEND": 0.0,
        "DOUTSTART": 0.0,
        "DOUTMID": 0.0,
    }

    for start in inflows:
        curr = start
        path_segments = []

        while curr in internal_set:
            row_data = streams_work.loc[streams_work["LINKNO"] == curr]
            if row_data.empty:
                break
            path_segments.append(row_data.iloc[0])
            if curr == target_exit:
                break
            curr = down_map.get(curr, -1)

        if not path_segments:
            continue

        path_length = sum(seg["Length"] for seg in path_segments)
        path_drop = (
            sum(seg["strmDrop"] for seg in path_segments)
            if "strmDrop" in path_segments[0]
            else 0.0
        )

        path_dout_end = (
            min(seg["DOUTEND"] for seg in path_segments)
            if "DOUTEND" in path_segments[0]
            else 0.0
        )
        path_dout_start = path_dout_end + path_length
        path_dout_mid = (path_dout_start + path_dout_end) / 2.0

        if path_length > max_path_len:
            max_path_len = path_length
            best_path_metrics = {
                "Length": path_length,
                "strmDrop": path_drop,
                "DOUTEND": path_dout_end,
                "DOUTSTART": path_dout_start,
                "DOUTMID": path_dout_mid,
            }

    ds = 0.0
    if "DSContArea" in streams_work.columns:
        outlet = streams_work.loc[streams_work["LINKNO"] == target_exit, "DSContArea"]
        if not outlet.empty:
            val = pd.to_numeric(outlet.iloc[0], errors="coerce")
            if pd.notna(val):
                ds = float(val)
    best_path_metrics["DSContArea"] = ds
    best_path_metrics["USContArea"] = max(0.0, ds - float(basin_area_m2))
    return best_path_metrics


def build_stream_agg_logic(streams):
    """Default dissolve aggregation: max for all attributes except Length."""
    agg_logic = {
        col: "max"
        for col in streams.columns
        if col not in ["geometry", "merged_ID", "LINKNO", "Length"]
    }
    agg_logic.update({
        "Length": "max",
        "DSContArea": "max",
        "USContArea": "max",
        "Magnitude": "max",
        "strmOrder": "max",
    })
    return agg_logic


def _ensure_lake_attribute_columns(basins: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Add the lake fields cleanGeofabric and basin aggregation expect."""
    defaults = {
        "is_lake": 0,
        "lake_id": -1,
        "lake_type": -1,
        "lake_area": 0.0,
        "frac_lake": 0.0,
    }
    out = basins
    for column, default in defaults.items():
        if column not in out.columns:
            out[column] = default
        else:
            out[column] = out[column].fillna(default)
    out["is_lake"] = out["is_lake"].astype(int)
    out["lake_id"] = out["lake_id"].astype(int)
    out["lake_type"] = pd.to_numeric(out["lake_type"], errors="coerce").fillna(-1).astype(int)
    return out


def apply_lake_metrics(streams_dissolved, lake_metrics):
    """Assign path-traced hydrometric values and recalculate Slope on merged links."""
    for merged_id, metrics in lake_metrics.items():
        idx = streams_dissolved["LINKNO"] == merged_id
        if streams_dissolved[idx].empty:
            continue

        for metric_name, value in metrics.items():
            if metric_name in streams_dissolved.columns:
                streams_dissolved.loc[idx, metric_name] = value

        if metrics["Length"] > 0 and "Slope" in streams_dissolved.columns:
            streams_dissolved.loc[idx, "Slope"] = metrics["strmDrop"] / metrics["Length"]
        elif "Slope" in streams_dissolved.columns:
            streams_dissolved.loc[idx, "Slope"] = 0.0


# ==============================================================================
# MAIN PIPELINE
# ==============================================================================
def process_reservoir_basins(paths: dict[str, str] | None = None):
    """
    Orchestrate the full lake-merge workflow.

    Per-lake loop:
      1. Get outflow/inflow pour points from snapped-outlets.shp
      2. Build and filter outflow candidates; pick winning outlet link
      3. Collect internal links to swallow
      4. Union swallowed subbasin polygons into one reservoir catchment

    Post-loop:
      5. Dissolve swallowed stream links; rewire DSLINKNO topology
      6. Export merged basins and streams
    """
    paths = paths or PATHS
    print("Loading files...")
    basins = gpd.read_file(paths["basins"])
    lakes = gpd.read_file(paths["lakes"])
    streams = gpd.read_file(paths["streams"])
    intersection = gpd.read_file(paths["intersection"])
    from utilities import export_shapefile, strip_point_join_artifacts

    gauges = strip_point_join_artifacts(gpd.read_file(paths["gauges"]))

    intersection["lake_id"] = parse_lake_id_column(intersection)

    # Align all layers to the stream network CRS
    target_crs = streams.crs
    no_lakes = not has_lake_features(lakes)
    if no_lakes:
        warn_no_lakes(paths["lakes"], "Skipping lake merges.")
    intersection = intersection.to_crs(target_crs)
    basins = basins.to_crs(target_crs)
    gauges = gauges.to_crs(target_crs)
    geofabric = gpd.read_file(PASS1_BASINS).to_crs(target_crs)
    domain = geofabric.geometry.union_all()

    overrides_gdf = load_overrides(OVERRIDES_CSV, target_crs.to_wkt())
    link_to_dout, link_to_accum, link_to_downstream, link_to_strmorder = build_stream_lookup_tables(streams)

    buffer_dist = estimate_search_buffer(basins, PASS3_WATERSHEDS_TIF)
    cell_size = buffer_dist / 0.75  # reverse the 0.75 factor to get DEM resolution

    if not no_lakes:
        lakes = lakes.to_crs(target_crs)
        if LAKE_ID_COLUMN not in lakes.columns:
            raise KeyError(
                f"Lake id column {LAKE_ID_COLUMN!r} is not on the lake file. "
                "Set LAKE_COLUMNS['id'] in study_settings.py."
            )
        lakes[LAKE_ID_COLUMN] = pd.to_numeric(lakes[LAKE_ID_COLUMN], errors="coerce").fillna(-2).astype(int)
    basins["DN"] = basins["DN"].astype(int)
    streams["LINKNO"] = streams["LINKNO"].astype(int)

    down_map = streams.set_index("LINKNO")["DSLINKNO"].to_dict()

    # Links that appear as someone else's DSLINKNO (network junctions / trunks).
    # Excluded from geometric swallow to avoid absorbing the main downstream stem.
    terminal_link_ids = set(streams["DSLINKNO"].unique())

    lake_to_links = {}      # lake_id -> list of internal link IDs to dissolve
    lake_to_basin_area = {}  # lake_id -> merged basin area (m²)
    lake_to_outlet = {}     # lake_id -> DSLINKNO of winning outlet (downstream link)
    lake_to_winner = {}     # lake_id -> winning outlet LINKNO itself
    all_swallowed_ids = set()
    catchment_results = []

    if no_lakes:
        unique_lakes = []
    else:
        unique_lakes = [lake_id for lake_id in intersection["lake_id"].unique() if lake_id >= 0]
    print(f"Processing {len(unique_lakes)} lakes...")

    # --- Per-lake processing ---
    for l_id in unique_lakes:
        if l_id < 0:
            continue

        out_pts = intersection[(intersection["lake_id"] == l_id) & (intersection["point_type"] == "outflow")]
        in_pts = intersection[(intersection["lake_id"] == l_id) & (intersection["point_type"] == "inflow")]
        lake_polys = lakes[lakes[LAKE_ID_COLUMN] == l_id]
        if lake_polys.empty:
            continue

        lake_geom = lake_polys.geometry.union_all()
        has_override = not overrides_gdf[overrides_gdf["lake_id"] == str(l_id)].empty
        # Prefer a real delineated outflow when US is off-domain but the DS outlet is not.
        boundary_outlet = None if has_override else off_domain_boundary_outlet(lake_geom, domain, streams)

        exit_links = set()
        if boundary_outlet is not None and out_pts.empty:
            print(
                f"Warning: lake {l_id} is off the geofabric domain. "
                "Outlet set to the center of the lake on the domain boundary."
            )
            _outlet_point, winner_id, exit_links = boundary_outlet
            # Each place the lake leaves is its own outflow, same as a normal lake.
            raw_outflow_candidates = set(exit_links) or {winner_id}
        else:
            if out_pts.empty:
                continue

            if boundary_outlet is not None:
                print(
                    f"Lake {l_id} crosses the geofabric domain edge, "
                    "but a delineated outlet was found; keeping the real outflow."
                )

            # B. Outlet selection
            outflow_candidates = build_outflow_candidates(
                out_pts, streams, buffer_dist, link_to_dout, link_to_accum, link_to_strmorder, gauges,
            )
            if not outflow_candidates:
                continue

            # All outflow link IDs (used as stop points during internal link tracing)
            raw_outflow_candidates = {c["link_no"] for c in outflow_candidates}
            surviving_candidates = filter_upstream_duplicate_outflows(outflow_candidates, link_to_downstream)
            if not surviving_candidates:
                continue

            winner_id = select_winning_outflow_link(l_id, surviving_candidates, overrides_gdf, cell_size)
            if winner_id is None:
                continue

        lake_to_outlet[l_id] = down_map.get(winner_id, -1)  # link downstream of the outlet
        lake_to_winner[l_id] = winner_id

        # C. Internal link identification
        internal_links = collect_internal_links(
            lake_geom, in_pts, raw_outflow_candidates, streams,
            buffer_dist, down_map, terminal_link_ids,
        )
        # Always swallow the winning outlet link so the merged unit keeps that DN
        # and the original winner polygon is not left behind.
        internal_links.add(winner_id)
        internal_links.update(exit_links)

        # Union subbasins whose DN matches swallowed internal links
        swallowed_basins = basins[basins["DN"].isin(internal_links)]
        if swallowed_basins.empty:
            continue

        all_swallowed_ids.update(internal_links)

        if len(exit_links) > 1:
            merged_geom = _sections_as_multipolygon(basins, internal_links, exit_links, down_map)
            if merged_geom is None:
                continue
        else:
            merged_geom = swallowed_basins.geometry.union_all()

        # Lake area column is km² (HydroLAKES Lake_area); convert to m².
        if LAKE_AREA_COLUMN not in lake_polys.columns:
            raise KeyError(
                f"Lake area column {LAKE_AREA_COLUMN!r} is not on the lake file. "
                "Set LAKE_COLUMNS['area'] in study_settings.py."
            )
        lake_area_km2 = float(pd.to_numeric(lake_polys.iloc[0][LAKE_AREA_COLUMN], errors="coerce") or 0.0)
        lake_area_m2 = lake_area_km2 * 1e6
        basin_area_m2 = float(areas_m2([merged_geom], target_crs).iloc[0])
        lake_to_links[l_id] = list(internal_links)
        lake_to_basin_area[l_id] = basin_area_m2

        # Fraction of the merged basin covered by lake (works if basins are later split).
        # Both areas are ground square metres; the polygon stays in the study CRS.
        intersection_geom = merged_geom.intersection(lake_geom)
        if basin_area_m2 > 0:
            intersection_m2 = float(areas_m2([intersection_geom], target_crs).iloc[0])
            fractional_lake_in_basin = intersection_m2 / basin_area_m2
        else:
            fractional_lake_in_basin = 0.0
        fractional_lake_in_basin = max(0.0, min(1.0, fractional_lake_in_basin))

        # Keep the winning outlet LINKNO as the basin DN so the primary ID
        # stays the stream-network ID (not a lake-offset or gauge ID).
        catchment_results.append({
            "DN": int(winner_id),
            "lake_id": l_id,
            "lake_type": _lake_type_value(lake_polys.iloc[0]),
            "geometry": merged_geom,
            "is_lake": 1,
            # Shapefile DBF fields are limited to 10 characters
            "lake_area": lake_area_m2,  # m²
            "frac_lake": fractional_lake_in_basin,
        })

    # --- D. Stream dissolve, hydrometric aggregation, and topology rewire ---
    print("Merging segments and recalculating hydrometric statistics...")
    streams_work = streams.copy()
    lake_metrics = {}
    swallowed_map = {}  # old LINKNO -> winning outlet LINKNO (merged lake ID)

    for l_id, links in lake_to_links.items():
        if not links:
            continue
        winner_id = lake_to_winner.get(l_id)
        if winner_id is None:
            continue
        new_id = int(winner_id)
        for link in links:
            swallowed_map[link] = new_id
        lake_metrics[new_id] = compute_lake_path_metrics(
            links, winner_id, streams_work, down_map,
            basin_area_m2=lake_to_basin_area.get(l_id, 0.0),
        )

    # Assign merged_ID: swallowed links get the winning outlet LINKNO; others keep LINKNO
    streams_work["merged_ID"] = streams_work["LINKNO"].replace(swallowed_map)

    streams_dissolved = (
        streams_work
        .dissolve(by="merged_ID", aggfunc=build_stream_agg_logic(streams))
        .reset_index()
        .rename(columns={"merged_ID": "LINKNO"})
    )

    apply_lake_metrics(streams_dissolved, lake_metrics)

    # Point each merged lake link at the link immediately downstream of the winner
    for l_id, ds_id in lake_to_outlet.items():
        winner_id = lake_to_winner.get(l_id)
        if winner_id is None:
            continue
        streams_dissolved.loc[streams_dissolved["LINKNO"] == int(winner_id), "DSLINKNO"] = ds_id

    # Redirect any DSLINKNO that pointed to a swallowed link to the merged winner ID
    streams_dissolved["DSLINKNO"] = streams_dissolved["DSLINKNO"].replace(swallowed_map)
    streams_dissolved = streams_dissolved.drop(columns=["USLINKNO1", "USLINKNO2"], errors="ignore")
    if "StraightL" in streams_dissolved.columns:
        streams_dissolved["StraightL"] = endpoint_lengths_m(
            streams_dissolved.geometry, streams_dissolved.crs
        ).to_numpy()

    # --- E. Assemble final basin fabric ---
    # Drop every swallowed subbasin, then append one merged reservoir polygon per lake.
    kept_basins = basins[~basins["DN"].isin(all_swallowed_ids)]
    if catchment_results:
        final_geofabric = pd.concat(
            [kept_basins, gpd.GeoDataFrame(catchment_results, crs=target_crs)],
            ignore_index=True,
        )
    else:
        final_geofabric = kept_basins.reset_index(drop=True).copy()
    final_geofabric = _ensure_lake_attribute_columns(final_geofabric)

    ensure_output_dirs()
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    from utilities import repair_flowpath_geometries

    # Coerce dissolved lines only. Polygons that share a DN are merged once,
    # in cleanGeofabric.
    streams_dissolved = repair_flowpath_geometries(streams_dissolved)
    export_shapefile(final_geofabric, str(WORKING_BASINS_MERGED))
    export_shapefile(streams_dissolved, str(WORKING_STREAMS_MERGED))
    print("Processing complete.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Merge subbasins and stream links that a lake splits.",
    )
    study_cli.add_settings_argument(parser)
    parser.add_argument("--basins", type=Path, help="Pass 3 watershed polygons.")
    parser.add_argument("--streams", type=Path, help="Pass 3 stream network.")
    parser.add_argument("--lakes", type=Path, help="Filtered lake polygons.")
    parser.add_argument("--outlets", type=Path, help="Snapped pour points.")
    parser.add_argument("--gauges", type=Path, help="Gauge points.")
    args = parser.parse_args()

    paths = dict(PATHS)
    if args.basins is not None:
        paths["basins"] = str(args.basins)
    if args.streams is not None:
        paths["streams"] = str(args.streams)
    if args.lakes is not None:
        paths["lakes"] = str(args.lakes)
    if args.outlets is not None:
        paths["intersection"] = str(args.outlets)
    if args.gauges is not None:
        paths["gauges"] = str(args.gauges)
    print(f"basins:  {paths['basins']}")
    print(f"streams: {paths['streams']}")
    print(f"lakes:   {paths['lakes']}")
    print(f"outlets: {paths['intersection']}")
    print(f"gauges:  {paths['gauges']}")
    process_reservoir_basins(paths)
