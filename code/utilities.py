"""Shared helpers for the delineation scripts.

Shapefile writing, optional outlet-override loading, and flowpath geometry.
"""

from __future__ import annotations

import os
from collections import defaultdict
from pathlib import Path

import geopandas as gpd
import pandas as pd
from pyproj import Geod
from shapely.geometry import LineString, MultiLineString, Point, box
from shapely.ops import linemerge, nearest_points, unary_union

# Global equal-area CRS in metres (WGS 84 / NSIDC EASE-Grid 2.0 Global).
# Polygon area is measured here. Length and distance use a WGS84 geodesic,
# because this projection does not preserve distance. Study geometries stay
# in their own CRS either way.
EQUAL_AREA_CRS = "EPSG:6933"
WGS84 = "EPSG:4326"
_GEOD = Geod(ellps="WGS84")

# ESRI Shapefile limits: 10-character column names, 254-character strings.
SHAPEFILE_MAX_NAME = 10
SHAPEFILE_MAX_STRING = 254

LAKE_AREA_M2 = "lake_area_m2"
LEGACY_LAKE_AREA = "lake_area"
LEGACY_BASIN_ID = "DN"

SHAPEFILE_COLUMN_RENAMES: dict[str, str] = {
    "STATION_NUMBER": "STATION_NO",
    "STATION_NAME": "STATION_NM",
    "unit_area_km2": "area_km2",
    LAKE_AREA_M2: LEGACY_LAKE_AREA,
}

# TauDEM cumulative/local areas in m² can exceed 1e10.
WIDE_AREA_FLOAT_COLS = frozenset({"DSContArea", "USContArea", "lake_area", "lake_area_m2"})


def _as_series(geometries, crs) -> gpd.GeoSeries:
    if isinstance(geometries, gpd.GeoSeries):
        series = geometries if geometries.crs is not None else geometries.set_crs(crs)
    else:
        series = gpd.GeoSeries(list(geometries), crs=crs)
    if series.crs is None:
        raise ValueError(
            "Cannot measure area or length without a CRS. "
            "The layer needs a geographic or projected coordinate system."
        )
    return series


def to_equal_area(geometries, crs) -> gpd.GeoSeries:
    """Copy geometries into the global equal-area CRS. Inputs are not changed."""
    return _as_series(geometries, crs).to_crs(EQUAL_AREA_CRS)


def to_wgs84(geometries, crs) -> gpd.GeoSeries:
    """Copy geometries to WGS84. Inputs are not changed."""
    return _as_series(geometries, crs).to_crs(WGS84)


def areas_m2(geometries, crs) -> pd.Series:
    """Ground area in square metres, one value per geometry."""
    return to_equal_area(geometries, crs).area.fillna(0.0)


def _geodesic_length(geom) -> float:
    if geom is None or geom.is_empty:
        return 0.0
    if geom.geom_type in ("Point", "MultiPoint"):
        return 0.0
    if geom.geom_type == "GeometryCollection":
        return float(sum(_geodesic_length(part) for part in geom.geoms))
    return float(_GEOD.geometry_length(geom))


def lengths_m(geometries, crs) -> pd.Series:
    """Geodesic length in metres, one value per geometry."""
    geographic = to_wgs84(geometries, crs)
    return pd.Series(
        (_geodesic_length(geom) for geom in geographic),
        index=geographic.index,
        dtype=float,
    )


def wgs84_point_coords(geometries, crs) -> tuple[list[float], list[float], pd.Index]:
    """Longitude, latitude, and index for each point. Empty geometries are dropped."""
    geographic = to_wgs84(geometries, crs)
    lon: list[float] = []
    lat: list[float] = []
    index: list = []
    for idx, geom in geographic.items():
        if geom is None or geom.is_empty:
            continue
        point = geom if geom.geom_type == "Point" else geom.representative_point()
        lon.append(float(point.x))
        lat.append(float(point.y))
        index.append(idx)
    return lon, lat, pd.Index(index)


def point_distances_m(lon, lat, index, target, crs) -> pd.Series:
    """Geodesic metres from each (lon, lat) to one target geometry in ``crs``."""
    if len(lon) == 0:
        return pd.Series(dtype=float)
    destination = to_wgs84([target], crs).iloc[0]
    if destination is None or destination.is_empty:
        return pd.Series(float("inf"), index=index)
    point = destination if destination.geom_type == "Point" else destination.representative_point()
    _, _, dist = _GEOD.inv(lon, lat, [float(point.x)] * len(lon), [float(point.y)] * len(lat))
    return pd.Series(dist, index=index, dtype=float)


def _endpoint_line(geom) -> LineString:
    """Straight segment between the first and last vertex, or an empty line."""
    if geom is None or getattr(geom, "is_empty", True):
        return LineString()
    if geom.geom_type == "MultiLineString":
        merged = linemerge(geom)
        if merged is not None and not merged.is_empty:
            geom = merged
    if geom.geom_type == "MultiLineString":
        parts = [part for part in geom.geoms if not part.is_empty]
        if not parts:
            return LineString()
        geom = max(parts, key=lambda part: part.length)
    if geom.geom_type != "LineString":
        return LineString()
    coords = list(geom.coords)
    if len(coords) < 2:
        return LineString()
    return LineString([coords[0], coords[-1]])


def endpoint_lengths_m(geometries, crs) -> pd.Series:
    """Straight-line ground distance in metres between each line's endpoints."""
    if isinstance(geometries, gpd.GeoSeries):
        index = geometries.index
        lines = [_endpoint_line(geom) for geom in geometries]
    else:
        lines = [_endpoint_line(geom) for geom in geometries]
        index = range(len(lines))
    return lengths_m(gpd.GeoSeries(lines, index=index, crs=crs), crs)


def strip_point_join_artifacts(gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Drop spatial-join bookkeeping and basin ids from point layers."""
    drop = {
        LEGACY_BASIN_ID,
        "index_right",
        "index_left",
    }
    cols = [c for c in gdf.columns if c in drop or c.startswith("index_")]
    if not cols:
        return gdf
    return gdf.drop(columns=cols)


def _line_parts(geom):
    if geom is None or geom.is_empty:
        return []
    if geom.geom_type == "LineString":
        return [geom]
    if geom.geom_type == "MultiLineString":
        return [part for part in geom.geoms if not part.is_empty]
    return []


def _geom_parts(geom):
    if geom is None or geom.is_empty:
        return []
    if geom.geom_type == "GeometryCollection":
        parts = []
        for piece in geom.geoms:
            parts.extend(_geom_parts(piece))
        return parts
    if geom.geom_type.startswith("Multi"):
        return [piece for piece in geom.geoms if not piece.is_empty]
    return [geom]


def _on_domain_boundary(point, domain_geom, tolerance):
    return point is not None and domain_geom.boundary.distance(point) <= tolerance


def raster_extent_polygon(raster, target_crs=None):
    """Return a shapely polygon for a raster's geographic extent.

    ``raster`` may be a path or an open GDAL dataset. When ``target_crs`` is
    set, the box is reprojected from the raster CRS into that CRS.
    """
    from osgeo import gdal

    owns_dataset = False
    if isinstance(raster, (str, Path, os.PathLike)):
        dataset = gdal.Open(str(raster))
        owns_dataset = True
    else:
        dataset = raster
    if dataset is None:
        raise FileNotFoundError(f"Could not open raster for extent: {raster}")

    try:
        gt = dataset.GetGeoTransform()
        x0, dx, _rx, y0, _ry, dy = gt
        x1 = x0 + dataset.RasterXSize * dx
        y1 = y0 + dataset.RasterYSize * dy
        extent = box(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
        raster_crs = dataset.GetProjection() or None
    finally:
        if owns_dataset:
            dataset = None

    if target_crs is None or not raster_crs:
        return extent
    return (
        gpd.GeoDataFrame(geometry=[extent], crs=raster_crs)
        .to_crs(target_crs)
        .geometry.iloc[0]
    )


def off_domain_boundary_outlet(lake_geom, domain_geom, streams):
    """Outlet where a lake runs off the DEM.

    ``domain_geom`` should be the DEM (or FDR) raster rectangle, not the
    geofabric basin union. Returns ``(point, link_id, exit_ids)`` when part of
    the lake lies outside that extent and a stream in the lake is terminal or
    meets the DEM edge. The point is the midpoint of the most downstream exit
    on the DEM boundary. ``exit_ids`` is every exit link, one per place the
    lake leaves. Returns None when the lake is inside the DEM or the stream
    keeps going to a real downstream link.

    Callers must prefer a real delineated outflow when one exists. An upstream
    edge crossing alone is not enough to replace a valid downstream outlet.
    """
    if lake_geom is None or lake_geom.is_empty or domain_geom is None or domain_geom.is_empty:
        return None
    if not lake_geom.is_valid:
        lake_geom = lake_geom.buffer(0)
    if not domain_geom.is_valid:
        domain_geom = domain_geom.buffer(0)

    outside = lake_geom.difference(domain_geom)
    if outside.is_empty or outside.area <= 0:
        return None

    crossings = [
        part for part in _geom_parts(lake_geom.intersection(domain_geom.boundary))
        if part.geom_type in ("LineString", "LinearRing", "Point") and part.length >= 0
    ]
    crossings = [part for part in crossings if part.geom_type == "Point" or part.length > 0]
    if not crossings:
        return None

    edge_tolerance = max(domain_geom.length, 1.0) * 1e-9
    hits = streams.iloc[list(streams.sindex.query(lake_geom, predicate="intersects"))]
    if hits.empty:
        return None

    qualified = []
    for _, row in hits.iterrows():
        dout = pd.to_numeric(row.get("DOUTEND"), errors="coerce")
        dout = float(dout) if pd.notna(dout) else float("inf")
        try:
            downstream = int(row["DSLINKNO"])
        except (TypeError, ValueError):
            downstream = -1
        ends = []
        for line in _line_parts(row.geometry):
            if len(line.coords) < 2:
                continue
            for coord in (line.coords[0], line.coords[-1]):
                end = Point(coord)
                if lake_geom.intersects(end):
                    ends.append(end)
            edge_hit = line.intersection(domain_geom.boundary)
            for piece in _geom_parts(edge_hit):
                if piece.geom_type == "Point":
                    ends.append(piece)
                elif piece.geom_type in ("LineString", "LinearRing") and piece.length > 0:
                    ends.append(piece.interpolate(0.5, normalized=True))
        if not ends:
            continue
        touches_edge = any(_on_domain_boundary(end, domain_geom, edge_tolerance) for end in ends)
        if downstream > 0 and not touches_edge:
            continue
        anchor = min(ends, key=lambda end: min(part.distance(end) for part in crossings))
        qualified.append((dout, anchor, int(row["LINKNO"])))

    if not qualified:
        return None

    _dout, anchor, link_id = min(qualified, key=lambda item: item[0])
    exit_ids = {link for _item_dout, _item_anchor, link in qualified}
    exit_part = min(crossings, key=lambda part: part.distance(anchor))
    if exit_part.geom_type == "Point":
        point = exit_part
    else:
        point = exit_part.interpolate(0.5, normalized=True)
    if not _on_domain_boundary(point, domain_geom, edge_tolerance):
        point = nearest_points(point, domain_geom.boundary)[1]
    return point, link_id, exit_ids


def rename_shapefile_columns(gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Rename columns to ≤10-character shapefile-safe names; existing targets win."""
    out = gdf
    for old, new in SHAPEFILE_COLUMN_RENAMES.items():
        if old not in out.columns or old == new:
            continue
        if new in out.columns:
            out = out.drop(columns=[old])
        else:
            out = out.rename(columns={old: new})
    return out


def check_shapefile_columns(gdf: gpd.GeoDataFrame, filename: str | Path) -> None:
    """Fail fast on names GDAL would truncate into duplicates."""
    seen: dict[str, str] = {}
    clashes: list[str] = []
    for col in gdf.columns:
        if col == gdf.geometry.name:
            continue
        key = str(col)[:SHAPEFILE_MAX_NAME].lower()
        if key in seen:
            clashes.append(f"{seen[key]} / {col}")
        seen[key] = str(col)
    if clashes:
        raise ValueError(
            f"{filename}: columns collide after 10-character shapefile truncation: "
            + ", ".join(clashes)
            + ". Rename them or write a GeoPackage instead."
        )


def prepare_shapefile_frame(gdf: gpd.GeoDataFrame, filename: str | Path) -> gpd.GeoDataFrame:
    """Extra columns removed, short names applied, strings capped at the DBF limit."""
    out = rename_shapefile_columns(gdf.copy())
    check_shapefile_columns(out, filename)
    for col in out.select_dtypes(include=["object", "string"]).columns:
        if col == out.geometry.name:
            continue
        text = out[col].where(out[col].isna(), out[col].astype(str))
        too_long = text.str.len() > SHAPEFILE_MAX_STRING
        if too_long.any():
            print(
                f"Warning: {int(too_long.sum())} value(s) in '{col}' exceed "
                f"{SHAPEFILE_MAX_STRING} characters and were truncated in {filename}"
            )
            out[col] = text.where(~too_long, text.str.slice(0, SHAPEFILE_MAX_STRING))
    return out


def _materialize_frame(gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Copy column values into a new frame so later writes are not on a slice."""
    geom_name = gdf.geometry.name
    data: dict[str, object] = {}
    for col in gdf.columns:
        if col == geom_name:
            continue
        series = gdf[col]
        if isinstance(series, pd.DataFrame):
            series = series.iloc[:, 0]
        data[col] = series.to_numpy(copy=True)
    # Keep the original index and pass geometry as a bare array. A dict of arrays
    # gets a fresh 0..n-1 index, and a GeoSeries would then be aligned to it by
    # label, which nulls or swaps geometries when the input index is not 0..n-1.
    frame = pd.DataFrame(data, index=gdf.index)
    geometry = gpd.array.from_shapely(list(gdf.geometry), crs=gdf.crs)
    frame[geom_name] = geometry
    return gpd.GeoDataFrame(frame, geometry=geom_name, crs=gdf.crs)


def has_lake_features(lakes) -> bool:
    """True when the lake layer has at least one non-empty geometry."""
    if lakes is None or getattr(lakes, "empty", True):
        return False
    geometry = lakes.geometry
    empty = geometry.is_empty
    if hasattr(empty, "fillna"):
        empty = empty.fillna(True)
    return bool((geometry.notna() & ~empty).any())


def warn_no_lakes(lakes_path, detail: str) -> None:
    """Print a non-fatal warning for a lake file that has no features."""
    print(f"WARNING: {lakes_path} contains no lakes. {detail}")


def _fiona_field_type(column: str, series: pd.Series) -> str:
    if pd.api.types.is_bool_dtype(series) or pd.api.types.is_integer_dtype(series):
        return "int"
    if pd.api.types.is_float_dtype(series):
        if column == "Slope":
            return "float:24.15"
        if column in WIDE_AREA_FLOAT_COLS:
            return "float:24.1"
        return "float:24.3"
    return f"str:{SHAPEFILE_MAX_STRING}"


def _write_empty_shapefile(
    gdf: gpd.GeoDataFrame,
    filename: str | Path,
    geometry_type: str | None,
) -> None:
    """Write a schema-only shapefile. An empty frame has no geometry type to infer."""
    geom_type = geometry_type
    if not geom_type:
        kinds = [kind for kind in gdf.geom_type.dropna().unique().tolist() if kind]
        geom_type = kinds[0] if len(kinds) == 1 else None
    if not geom_type:
        raise ValueError(
            f"{filename}: an empty shapefile needs a geometry type such as Point or Polygon."
        )
    properties = {}
    geom_name = gdf.geometry.name
    for col in gdf.columns:
        if col == geom_name:
            continue
        series = gdf[col]
        if isinstance(series, pd.DataFrame):
            series = series.iloc[:, 0]
        properties[col] = _fiona_field_type(col, series)
    schema = {"geometry": geom_type, "properties": properties}
    try:
        gdf.to_file(filename, driver="ESRI Shapefile", schema=schema, engine="fiona")
    except Exception as exc:
        print(
            f"Fiona export failed for {filename} ({exc}); "
            f"writing an empty {geom_type} shapefile."
        )
        gdf.to_file(
            filename,
            driver="ESRI Shapefile",
            engine="pyogrio",
            geometry_type=geom_type,
        )


def export_shapefile(
    gdf: gpd.GeoDataFrame,
    filename: str | Path,
    geometry_type: str | None = None,
) -> None:
    """Write a shapefile with short column names and wide DBF floats (Fiona schema)."""
    export_gdf = prepare_shapefile_frame(gdf, filename)
    if not export_gdf.columns.is_unique:
        export_gdf = export_gdf.loc[:, ~export_gdf.columns.duplicated()]
    # New columns from copied arrays. Wrapping the same frame keeps pandas'
    # "copy of a slice" flag and warns on the next column write.
    export_gdf = _materialize_frame(export_gdf)

    float_cols = export_gdf.select_dtypes(include=["float64", "float32"]).columns
    for col in float_cols:
        if col != "Slope":
            series = export_gdf[col]
            if isinstance(series, pd.DataFrame):
                series = series.iloc[:, 0]
            export_gdf[col] = pd.to_numeric(series, errors="coerce").fillna(0.0).round(3)

    if "Slope" in export_gdf.columns:
        export_gdf["Slope"] = pd.to_numeric(export_gdf["Slope"], errors="coerce").fillna(0.0)

    int_cols = export_gdf.select_dtypes(include=["int64", "int32"]).columns
    for col in int_cols:
        export_gdf[col] = export_gdf[col].fillna(-1).astype(int)

    if len(export_gdf) == 0:
        _write_empty_shapefile(export_gdf, filename, geometry_type)
        return

    try:
        schema = gpd.io.file.infer_schema(export_gdf)
        for col in float_cols:
            if col not in schema["properties"] or col == "Slope":
                continue
            if col in WIDE_AREA_FLOAT_COLS:
                schema["properties"][col] = "float:24.1"
            else:
                schema["properties"][col] = "float:24.3"
        export_gdf.to_file(filename, driver="ESRI Shapefile", schema=schema, engine="fiona")
    except Exception as exc:
        print(
            f"Fiona export failed for {filename} ({exc}); writing with the default engine. "
            "Very large float values may lose precision in the narrow default DBF width."
        )
        export_gdf.to_file(filename, driver="ESRI Shapefile")


def load_overrides(overrides_csv_path: str, target_crs) -> gpd.GeoDataFrame:
    """Load optional manual outlet overrides (lat/lon per lake_id) and reproject."""
    if not os.path.exists(overrides_csv_path):
        return gpd.GeoDataFrame(columns=["lake_id", "lat", "lon", "geometry"], crs="EPSG:4326")

    overrides_df = pd.read_csv(overrides_csv_path)
    overrides_df["lake_id"] = overrides_df["lake_id"].astype(str).str.strip()
    geometry = gpd.points_from_xy(overrides_df["lon"], overrides_df["lat"])
    return gpd.GeoDataFrame(overrides_df, geometry=geometry, crs="EPSG:4326").to_crs(target_crs)


# TauDEM stream and basin id columns.
LINKNO = "LINKNO"
DSLINKNO = "DSLINKNO"
BASIN_ID = "DN"
DEFAULT_OUTLET_SENTINEL = -9999
_US_LINK_COLS = ("USLINKNO1", "USLINKNO2")
_AREA_COLS = ("area_km2", "lake_area")
_GAUGE_COLS = ("STATION_NU", "STATION_NO", "STATION_NUMBER")


def normalize_id(value: object) -> str:
    """Render an identifier as text, collapsing integral floats (``1.0`` -> ``"1"``)."""
    if value is None:
        return ""
    try:
        if value != value:  # NaN
            return ""
    except (TypeError, ValueError):
        pass
    if isinstance(value, bool):
        return str(int(value))
    if isinstance(value, float) or type(value).__name__.startswith("float"):
        f = float(value)
        return str(int(f)) if f.is_integer() else str(f)
    text = str(value).strip()
    if text.lower() in ("nan", "none", "<na>"):
        return ""
    try:
        f = float(text)
    except ValueError:
        return text
    return str(int(f)) if f.is_integer() and "." in text else text


def _down_col(frame: gpd.GeoDataFrame) -> str | None:
    if DSLINKNO in frame.columns:
        return DSLINKNO
    return None


def _line_parts(geom) -> list[LineString]:
    """Non-empty line parts, including lines stored inside a GeometryCollection."""
    if geom is None:
        return []
    try:
        if pd.isna(geom):
            return []
    except (TypeError, ValueError):
        pass
    if getattr(geom, "is_empty", True):
        return []
    gtype = getattr(geom, "geom_type", "")
    if gtype == "LineString":
        return [geom] if geom.length > 0 else []
    if gtype in ("MultiLineString", "GeometryCollection"):
        parts: list[LineString] = []
        for part in geom.geoms:
            parts.extend(_line_parts(part))
        return parts
    return []


def _coord_key(coord) -> tuple[float, float]:
    return (round(float(coord[0]), 6), round(float(coord[1]), 6))


def _merge_single_path(parts: list[LineString]) -> LineString | None:
    """
    Join parts that form one path.

    A branch (a vertex where three or more ends meet) or a gap (more than one
    path) is left alone. The merged line starts at the pour point: the path end
    that is a part's first vertex and not another part's last vertex.
    """
    ends: list[tuple[tuple, tuple]] = []
    for part in parts:
        coords = list(part.coords)
        if len(coords) < 2:
            return None
        ends.append((coords[0], coords[-1]))

    degree: dict[tuple[float, float], int] = defaultdict(int)
    incidents: dict[tuple[float, float], list[tuple[int, bool]]] = defaultdict(list)
    for index, (start, end) in enumerate(ends):
        start_key = _coord_key(start)
        end_key = _coord_key(end)
        if start_key == end_key:
            return None
        degree[start_key] += 1
        degree[end_key] += 1
        incidents[start_key].append((index, True))
        incidents[end_key].append((index, False))

    if any(count > 2 for count in degree.values()):
        return None
    endpoints = [key for key, count in degree.items() if count == 1]
    if len(endpoints) != 2:
        return None

    start_keys = {_coord_key(start) for start, _ in ends}
    end_keys = {_coord_key(end) for _, end in ends}
    pour_points = [key for key in endpoints if key in start_keys and key not in end_keys]
    if len(pour_points) != 1:
        return None

    visited: set[int] = set()
    merged: list[tuple] = []
    key = pour_points[0]
    while True:
        choices = [item for item in incidents[key] if item[0] not in visited]
        if not choices:
            break
        if len(choices) != 1:
            return None
        index, at_start = choices[0]
        visited.add(index)
        coords = list(parts[index].coords)
        if not at_start:
            coords = list(reversed(coords))
        merged.extend(coords if not merged else coords[1:])
        key = _coord_key(ends[index][1] if at_start else ends[index][0])

    if len(visited) != len(parts) or len(merged) < 2:
        return None
    return LineString(merged)


def coerce_flowpath_geometry(geom):
    """
    LineString or MultiLineString for a flowpath.

    GeometryCollections are reduced to their line parts. One continuous path is
    joined, with its pour point at the first vertex. Disconnected parts and
    branches are returned as a MultiLineString in their original directions.
    Returns None when no line remains.
    """
    parts = _line_parts(geom)
    if not parts:
        return None
    if len(parts) == 1:
        return parts[0]
    merged = _merge_single_path(parts)
    if merged is not None:
        return merged
    return MultiLineString(parts)


def _as_linestring(geom) -> LineString | None:
    """One line for point placement. Branches are not joined; the longest part is used."""
    coerced = coerce_flowpath_geometry(geom)
    if coerced is None:
        return None
    if coerced.geom_type == "LineString":
        return coerced
    parts = _line_parts(coerced)
    if not parts:
        return None
    return max(parts, key=lambda part: part.length)


def _apply_coerce(streams: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    out = streams.copy()
    geoms = [coerce_flowpath_geometry(geom) for geom in out.geometry]
    return out.set_geometry(gpd.GeoSeries(geoms, index=out.index, crs=out.crs))


def _parse_downstream_id(down_val: object, outlet_sentinel: int) -> str:
    """Downstream catchment id as text; ``""`` at the domain outlet."""
    text = normalize_id(down_val)
    try:
        down_num = float(text)
    except ValueError:
        return text
    if down_num <= 0 or down_num == outlet_sentinel:
        return ""
    return text


def _basin_id_column(basins: gpd.GeoDataFrame, stream_ids: set[str]) -> str | None:
    best = None
    best_n = 0
    for col in (LINKNO, BASIN_ID):
        if col not in basins.columns:
            continue
        matched = sum(normalize_id(value) in stream_ids for value in basins[col])
        if matched > best_n:
            best, best_n = col, matched
    return best


def _id_value(text: str) -> int | str:
    try:
        number = float(text)
    except ValueError:
        return text
    return int(number) if number.is_integer() else text


def _show_ids(ids: list[str]) -> str:
    shown = ", ".join(ids[:8])
    extra = f" … ({len(ids)} total)" if len(ids) > 8 else ""
    return shown + extra


def _station_text(value: object) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if not text or text.lower() in ("nan", "none"):
        return ""
    return text


def _add_station(hits: dict[str, list[str]], basin_id: str, text: str) -> None:
    parts = hits.setdefault(basin_id, [])
    for piece in text.split(","):
        piece = piece.strip()
        if piece and piece not in parts:
            parts.append(piece)


def _gauge_hits(
    basins: gpd.GeoDataFrame,
    basin_col: str,
    gauges: gpd.GeoDataFrame | None,
) -> dict[str, list[str]]:
    """Basin id to station ids. A basin with a gauge and no readable id is included."""
    hits: dict[str, list[str]] = {}
    for column in _GAUGE_COLS:
        if column not in basins.columns:
            continue
        for basin_id, value in zip(basins[basin_col], basins[column]):
            text = _station_text(value)
            if text:
                _add_station(hits, normalize_id(basin_id), text)
    if gauges is None or getattr(gauges, "empty", True):
        return hits
    points = gauges
    if points.crs is not None and basins.crs is not None and points.crs != basins.crs:
        points = points.to_crs(basins.crs)
    station_col = next((column for column in _GAUGE_COLS if column in points.columns), None)
    point_cols = [points.geometry.name] + ([station_col] if station_col else [])
    joined = gpd.sjoin(
        points[point_cols],
        basins[[basin_col, basins.geometry.name]],
        how="inner",
        predicate="intersects",
    )
    if station_col is None:
        for basin_id in joined[basin_col]:
            hits.setdefault(normalize_id(basin_id), [])
        return hits
    for basin_id, value in zip(joined[basin_col], joined[station_col]):
        basin_key = normalize_id(basin_id)
        text = _station_text(value)
        if text:
            _add_station(hits, basin_key, text)
        else:
            hits.setdefault(basin_key, [])
    return hits


def _merge_station_ids(
    basins: gpd.GeoDataFrame,
    target_at: int,
    source_at: list[int],
    hits: dict[str, list[str]],
    basin_ids_at: dict[int, str],
) -> None:
    """Append gauge station ids from the absorbed basins onto the receiver."""
    column = next((name for name in _GAUGE_COLS if name in basins.columns), "STATION_NU")
    if column not in basins.columns:
        basins[column] = ""
    parts: list[str] = []
    for index in (target_at, *source_at):
        for piece in _station_text(basins.iloc[index][column]).split(","):
            piece = piece.strip()
            if piece and piece not in parts:
                parts.append(piece)
        for piece in hits.get(basin_ids_at.get(index, ""), []):
            if piece not in parts:
                parts.append(piece)
    basins.at[basins.index[target_at], column] = ", ".join(parts)


def _polygon(geom):
    """Polygon used for overlap tests. Invalid rings are repaired first."""
    if geom is None or getattr(geom, "is_empty", True):
        return None
    if not getattr(geom, "is_valid", True):
        try:
            from shapely import make_valid
            geom = make_valid(geom)
        except Exception:
            geom = geom.buffer(0)
    if geom is None or getattr(geom, "is_empty", True):
        return None
    return geom


def _adjacent_channel(
    basins: gpd.GeoDataFrame,
    positions: dict[str, int],
    basin_id: str,
    receivers: set[str],
) -> str | None:
    """Channelled basin that this catchment overlaps, borders, or touches."""
    index = positions.get(basin_id)
    if index is None or not receivers:
        return None
    geom = _polygon(basins.geometry.iloc[index])
    if geom is None:
        return None
    best: str | None = None
    best_score = (0.0, 0.0)
    nearest: str | None = None
    nearest_dist = None
    nearest_reach = 0.0
    for channel_id in receivers:
        if channel_id == basin_id:
            continue
        other_at = positions.get(channel_id)
        if other_at is None:
            continue
        other = _polygon(basins.geometry.iloc[other_at])
        if other is None:
            continue
        overlap_geom = geom.intersection(other)
        overlap = float(areas_m2([overlap_geom], basins.crs).iloc[0]) if not overlap_geom.is_empty else 0.0
        shared = geom.boundary.intersection(other.boundary)
        length = float(lengths_m([shared], basins.crs).iloc[0]) if not shared.is_empty else 0.0
        score = (overlap, length)
        if score > best_score:
            best_score = score
            best = channel_id
        near_a, near_b = nearest_points(geom, other)
        dist = float(point_distances_m(*wgs84_point_coords([near_a], basins.crs), near_b, basins.crs).iloc[0])
        if nearest_dist is None or dist < nearest_dist:
            nearest_dist = dist
            nearest = channel_id
            nearest_reach = float(lengths_m([geom.boundary], basins.crs).iloc[0])
    if best is not None and best_score > (0.0, 0.0):
        return best
    if nearest is None or nearest_dist is None:
        return None
    # A corner touch, or a seam that is only a short gap after dissolve.
    # nearest_dist and the reach are ground metres from the equal-area copy.
    tolerance = max(1.0, nearest_reach * 1e-4)
    if nearest_dist <= tolerance:
        return nearest
    return None


def fold_lineless_catchments(
    streams: gpd.GeoDataFrame,
    basins: gpd.GeoDataFrame,
    outlet_sentinel: int = DEFAULT_OUTLET_SENTINEL,
    gauges: gpd.GeoDataFrame | None = None,
) -> tuple[gpd.GeoDataFrame, gpd.GeoDataFrame]:
    """
    Union each basin that has no channel into a basin that does.

    Candidates are reaches with no line and basins whose id is not a channel
    with a line, including basins that have no stream row. The empty reach is
    removed and no replacement line is drawn. A gauge basin joins the upstream
    main channel, so that channel's pour point stays put and only area and
    station ids move. Any other catchment joins the next downstream channel
    that has both a line and a basin. A catchment with no downstream channel
    joins the upstream main channel, so that channel becomes the outlet and its
    pour point stays put. A basin that still has nowhere to go joins the
    channelled basin it overlaps or touches. Inflows of a removed reach are
    pointed past it. A reach is not left behind as a basin with no stream.
    """
    streams = _apply_coerce(streams)
    basins = basins.copy().reset_index(drop=True)
    if streams is None or streams.empty:
        return streams, basins

    link_col = LINKNO
    down_col = _down_col(streams)
    if down_col is None or link_col not in streams.columns:
        return streams, basins

    link_ids = [normalize_id(value) for value in streams[link_col]]
    down_ids = [
        _parse_downstream_id(value, outlet_sentinel) for value in streams[down_col]
    ]
    has_line = [coerce_flowpath_geometry(geom) is not None for geom in streams.geometry]
    known_channels = {link_ids[i] for i, present in enumerate(has_line) if present and link_ids[i]}
    stream_lineless = {link_ids[i] for i, present in enumerate(has_line) if not present and link_ids[i]}
    stream_ids = set(link_ids)
    basin_col = _basin_id_column(basins, stream_ids)
    basin_ids = [
        normalize_id(value) for value in basins[basin_col]
    ] if basin_col else []
    # Basins with no channel are folded first, including ones that have no stream
    # row at all. Those are the catchments that would otherwise outnumber streams.
    orphan_basins = {basin_id for basin_id in basin_ids if basin_id and basin_id not in known_channels}
    lineless = stream_lineless | orphan_basins
    if not lineless:
        return streams, basins

    basin_id_set = {basin_id for basin_id in basin_ids if basin_id}
    # Area only moves onto a reach that still has a line and a basin polygon.
    receivers = (known_channels & basin_id_set) if basin_id_set else set(known_channels)

    downstream = dict(zip(link_ids, down_ids))
    basin_down = _down_col(basins)
    if basin_col and basin_down:
        for basin_id, down in zip(basins[basin_col], basins[basin_down]):
            key = normalize_id(basin_id)
            if key and key not in downstream:
                downstream[key] = _parse_downstream_id(down, outlet_sentinel)
    for column in _US_LINK_COLS:
        if column not in streams.columns:
            continue
        for link, upstream in zip(link_ids, streams[column]):
            upstream_id = normalize_id(upstream)
            link_id = normalize_id(link)
            if upstream_id and upstream_id not in downstream and link_id in known_channels:
                downstream[upstream_id] = link_id
    link_pos = {link_ids[i]: i for i in range(len(link_ids)) if link_ids[i]}
    inflows: dict[str, list[str]] = defaultdict(list)
    for source, target in downstream.items():
        if source and target:
            inflows[target].append(source)

    gauge_hits = _gauge_hits(basins, basin_col, gauges) if basin_col else {}
    gauge_ids = set(gauge_hits)
    area_pos = {}
    if basin_col is not None and "area_km2" in basins.columns:
        area_pos = {
            normalize_id(basin_id): float(area) if pd.notna(area) else 0.0
            for basin_id, area in zip(
                basins[basin_col],
                pd.to_numeric(basins["area_km2"], errors="coerce"),
            )
            if normalize_id(basin_id)
        }

    def _weight(fid: str) -> float:
        position = link_pos.get(fid)
        if position is not None and "DSContArea" in streams.columns:
            value = pd.to_numeric(streams.iloc[position]["DSContArea"], errors="coerce")
            if pd.notna(value):
                return float(value)
        return area_pos.get(fid, 0.0)

    def channel_below(fid: str) -> str | None:
        seen = set()
        current = fid
        while current and current not in receivers:
            if current in seen:
                return None
            seen.add(current)
            nxt = downstream.get(current, "")
            if not nxt:
                return None
            current = nxt
        return current or None

    def channel_above(fid: str) -> str | None:
        """Upstream main channel: the inflow with the largest drainage area."""
        seen = set()
        current = fid
        while current not in seen:
            seen.add(current)
            upstreams = [up for up in inflows.get(current, []) if up not in seen]
            if not upstreams:
                return None
            main = max(upstreams, key=lambda up: (_weight(up), up))
            if main in receivers:
                return main
            if main not in lineless:
                return None
            current = main
        return None

    # Receiver of area and station ids. skip_to is where inflows are pointed
    # after the empty reach is removed. For a gauge those differ: area goes
    # upstream, topology skips ahead to the gauge's old downstream link.
    fold_to: dict[str, str] = {}
    skip_to: dict[str, str] = {}
    unresolved_down: list[str] = []
    unresolved_gauge: list[str] = []
    for fid in sorted(lineless):
        if fid in gauge_ids:
            target = channel_above(fid)
            if target is not None:
                fold_to[fid] = target
                skip_to[fid] = channel_below(fid) or ""
                continue
            target = channel_below(fid)
            if target is None:
                unresolved_gauge.append(fid)
                continue
            fold_to[fid] = target
            skip_to[fid] = target
        else:
            target = channel_below(fid)
            if target is None:
                # No channel downstream. Keep the area on the upstream main
                # channel; that channel's pour point stays where it is.
                target = channel_above(fid)
                if target is None:
                    unresolved_down.append(fid)
                    continue
            fold_to[fid] = target
            skip_to[fid] = target

    if (unresolved_down or unresolved_gauge) and basin_col is not None:
        positions_now = {
            normalize_id(value): index
            for index, value in enumerate(basins[basin_col])
            if normalize_id(value)
        }
        still_down: list[str] = []
        still_gauge: list[str] = []
        for fid in unresolved_down + unresolved_gauge:
            target = _adjacent_channel(basins, positions_now, fid, receivers)
            if target is None:
                if fid in unresolved_gauge:
                    still_gauge.append(fid)
                else:
                    still_down.append(fid)
                continue
            fold_to[fid] = target
            skip_to[fid] = target
        unresolved_down = still_down
        unresolved_gauge = still_gauge

    if unresolved_down:
        print(
            "Left catchment(s) with no channel and no downstream channel; "
            f"no line was added: {_show_ids(unresolved_down)}"
        )
    if unresolved_gauge:
        print(
            "Left gauge catchment(s) with no channel and no upstream channel; "
            f"no line was added: {_show_ids(unresolved_gauge)}"
        )
    if not fold_to:
        return streams, basins

    def resolve(fid: str) -> str:
        seen = set()
        current = fid
        while current in skip_to:
            if current in seen:
                break
            seen.add(current)
            current = skip_to[current]
            if not current:
                return ""
        return current

    def rewire(frame: gpd.GeoDataFrame) -> None:
        column = _down_col(frame)
        if column is None:
            return
        id_col = next(
            (name for name in (LINKNO, BASIN_ID) if name in frame.columns),
            None,
        )
        own_ids = [normalize_id(value) for value in frame[id_col]] if id_col else [""] * len(frame)
        updated = []
        for own, value in zip(own_ids, frame[column]):
            parsed = _parse_downstream_id(value, outlet_sentinel)
            if parsed not in skip_to:
                updated.append(value)
                continue
            resolved = resolve(parsed)
            # The channel that absorbed an outlet must not point at itself.
            if not resolved or resolved == own:
                updated.append(outlet_sentinel)
            else:
                updated.append(_id_value(resolved))
        frame[column] = updated

    rewire(streams)
    rewire(basins)

    if basin_col is not None:
        positions = {
            normalize_id(value): index
            for index, value in enumerate(basins[basin_col])
            if normalize_id(value)
        }
        grouped: dict[str, list[str]] = defaultdict(list)
        for source, target in fold_to.items():
            grouped[target].append(source)

        geometries = list(basins.geometry)
        for target, sources in grouped.items():
            target_at = positions.get(target)
            source_at = [positions[source] for source in sources if source in positions]
            if target_at is None:
                continue
            pieces = [geometries[target_at], *[geometries[index] for index in source_at]]
            pieces = [
                geom for geom in pieces
                if geom is not None and not getattr(geom, "is_empty", True)
            ]
            if len(pieces) >= 2:
                geometries[target_at] = unary_union(pieces)
            for column in _AREA_COLS:
                if column not in basins.columns or not source_at:
                    continue
                added = pd.to_numeric(basins.iloc[source_at][column], errors="coerce").fillna(0).sum()
                current = pd.to_numeric(basins.iloc[target_at][column], errors="coerce")
                current = 0.0 if pd.isna(current) else float(current)
                basins.at[basins.index[target_at], column] = current + float(added)
            if {"frac_lake", "lake_area", "area_km2"} <= set(basins.columns):
                area_m2 = float(basins.iloc[target_at]["area_km2"]) * 1e6
                lake_m2 = pd.to_numeric(basins.iloc[target_at]["lake_area"], errors="coerce")
                lake_m2 = 0.0 if pd.isna(lake_m2) else float(lake_m2)
                if area_m2 > 0:
                    basins.at[basins.index[target_at], "frac_lake"] = max(0.0, min(1.0, lake_m2 / area_m2))
            _merge_station_ids(
                basins, target_at, source_at, gauge_hits,
                {index: basin_id for basin_id, index in positions.items()},
            )

        basins = basins.set_geometry(geometries, crs=basins.crs)
        drop_at = [
            positions[source]
            for target, sources in grouped.items()
            if target in positions
            for source in sources
            if source in positions
        ]
        if drop_at:
            basins = basins.drop(basins.index[drop_at]).reset_index(drop=True)

    for column in _US_LINK_COLS:
        if column not in streams.columns:
            continue
        streams[column] = [
            -1 if normalize_id(value) in fold_to else value
            for value in streams[column]
        ]

    streams = streams.loc[~streams[link_col].map(normalize_id).isin(fold_to)].reset_index(drop=True)
    folded_down = sorted(fid for fid in fold_to if fid not in gauge_ids)
    folded_gauge = sorted(fid for fid in fold_to if fid in gauge_ids)
    if folded_down:
        print(
            f"Folded {len(folded_down)} catchment(s) with no channel into the downstream channel: "
            f"{_show_ids(folded_down)}"
        )
    if folded_gauge:
        print(
            f"Folded {len(folded_gauge)} gauge catchment(s) into the upstream channel: "
            f"{_show_ids(folded_gauge)}"
        )
    return streams, basins


def repair_flowpath_geometries(
    streams: gpd.GeoDataFrame,
    basins: gpd.GeoDataFrame | None = None,
    outlet_sentinel: int = DEFAULT_OUTLET_SENTINEL,
    gauges: gpd.GeoDataFrame | None = None,
):
    """
    Normalize reach geometries.

    With ``basins``, catchments that have no line are merged into a channelled
    catchment and the empty reach is removed. Gauge catchments merge upstream.
    The return value is ``(streams, basins)``. Without ``basins``, geometries are
    only normalized and the stream frame is returned. Empty reaches are not given
    a new line.
    """
    if streams is None or streams.empty:
        return (streams, basins) if basins is not None else streams
    if basins is None:
        return _apply_coerce(streams)
    return fold_lineless_catchments(
        streams, basins, outlet_sentinel=outlet_sentinel, gauges=gauges,
    )
