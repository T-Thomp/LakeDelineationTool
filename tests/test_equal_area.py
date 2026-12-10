"""Ground area and length do not depend on the study CRS."""

import geopandas as gpd
import pytest
from shapely.geometry import LineString, Point, box

from utilities import (
    areas_m2,
    endpoint_lengths_m,
    lengths_m,
    point_distances_m,
    to_equal_area,
    wgs84_point_coords,
)


def _degree_box():
    """One degree of longitude by one degree of latitude in southern Alberta."""
    return gpd.GeoSeries([box(-114.0, 51.0, -113.0, 52.0)], crs="EPSG:4326")


def test_geographic_area_is_ground_square_kilometres():
    geographic = _degree_box()
    km2 = float(areas_m2(geographic, geographic.crs).iloc[0]) / 1e6
    # Near 51.5 N a degree of latitude is ~111 km and a degree of longitude ~69 km.
    assert 7000 < km2 < 8500
    assert geographic.crs.to_epsg() == 4326


def test_projected_and_geographic_areas_match():
    geographic = _degree_box()
    projected = geographic.to_crs(32612)
    geographic_km2 = float(areas_m2(geographic, geographic.crs).iloc[0])
    projected_km2 = float(areas_m2(projected, projected.crs).iloc[0])
    assert projected_km2 == pytest.approx(geographic_km2, rel=0.01)
    assert projected.crs.to_epsg() == 32612


def test_one_degree_of_latitude_is_about_111_km():
    line = gpd.GeoSeries(
        [LineString([(-114.0, 51.0), (-114.0, 52.0)])],
        crs="EPSG:4326",
    )
    metres = float(lengths_m(line, line.crs).iloc[0])
    assert metres == pytest.approx(111_200, rel=0.02)
    straight = float(endpoint_lengths_m(line, line.crs).iloc[0])
    assert straight == pytest.approx(metres, rel=0.001)


def test_equal_area_copy_does_not_change_the_input():
    geographic = _degree_box()
    measured = to_equal_area(geographic, geographic.crs)
    assert geographic.crs.to_epsg() == 4326
    assert measured.crs.to_epsg() == 6933
    assert measured.iloc[0].distance(Point(0, 0)) > 1


def test_gauge_distance_is_geodesic_metres():
    gauges = gpd.GeoSeries([Point(-114.0, 51.0), Point(-114.0, 52.0)], crs="EPSG:4326")
    lon, lat, index = wgs84_point_coords(gauges, gauges.crs)
    distances = point_distances_m(lon, lat, index, Point(-114.0, 51.0), gauges.crs)
    assert float(distances.iloc[0]) == pytest.approx(0.0, abs=1.0)
    assert float(distances.iloc[1]) == pytest.approx(111_200, rel=0.02)


def test_missing_crs_is_rejected():
    naked = gpd.GeoSeries([box(0, 0, 1, 1)])
    with pytest.raises(ValueError, match="without a CRS"):
        areas_m2(naked, None)
