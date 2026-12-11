"""Lakes that leave the DEM keep a boundary outlet only when they die there."""

import geopandas as gpd
from shapely.geometry import LineString, box

from utilities import off_domain_boundary_outlet, raster_extent_polygon


def _streams(link, downstream, end):
    return gpd.GeoDataFrame(
        {
            "LINKNO": [link],
            "DSLINKNO": [downstream],
            "DOUTEND": [1.0],
            "geometry": [LineString([(9, 2), end])],
        }
    )


def test_terminal_lake_off_dem_uses_boundary_midpoint():
    dem = box(0, 0, 10, 10)
    lake = box(8, -1, 12, 4)
    point, link, exits = off_domain_boundary_outlet(lake, dem, _streams(1, -1, (9, 0)))
    assert link == 1
    assert exits == {1}
    assert point.distance(dem.boundary) < 1e-6
    assert point.distance(dem) < 1e-6


def test_lake_inside_dem_is_unchanged():
    dem = box(0, 0, 10, 10)
    lake = box(1, 1, 3, 3)
    assert off_domain_boundary_outlet(lake, dem, _streams(1, -1, (2, 1))) is None


def test_stream_that_continues_is_unchanged():
    dem = box(0, 0, 10, 10)
    lake = box(8, -1, 12, 4)
    # End is inside the lake and inside the DEM, and the link continues.
    assert off_domain_boundary_outlet(lake, dem, _streams(1, 5, (9, 1))) is None


def test_three_exits_use_the_downstream_dem_boundary():
    dem = box(0, 0, 10, 10)
    lake = box(4, -2, 6, 2).union(box(8, 4, 12, 6)).union(box(4, 8, 6, 12))
    streams = gpd.GeoDataFrame(
        {
            "LINKNO": [1, 2],
            "DSLINKNO": [-1, -1],
            "DOUTEND": [1.0, 50.0],
            "geometry": [
                LineString([(5, 1), (5, 0)]),
                LineString([(9, 5), (10, 5)]),
            ],
        }
    )
    point, link, exits = off_domain_boundary_outlet(lake, dem, streams)
    assert link == 1
    assert exits == {1, 2}
    assert point.distance(dem.boundary) < 1e-6
    assert point.distance(dem) < 1e-6
    assert abs(point.y) < 1e-6


def test_raster_extent_polygon_matches_geotransform(tmp_path):
    try:
        from osgeo import gdal, osr
    except ImportError as exc:
        import pytest
        pytest.skip(str(exc))

    path = tmp_path / "dem.tif"
    driver = gdal.GetDriverByName("GTiff")
    ds = driver.Create(str(path), 10, 5, 1, gdal.GDT_Float32)
    ds.SetGeoTransform([100.0, 2.0, 0.0, 200.0, 0.0, -2.0])
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(32612)
    ds.SetProjection(srs.ExportToWkt())
    ds.GetRasterBand(1).Fill(1)
    ds = None

    extent = raster_extent_polygon(path)
    assert abs(extent.bounds[0] - 100.0) < 1e-9
    assert abs(extent.bounds[1] - 190.0) < 1e-9
    assert abs(extent.bounds[2] - 120.0) < 1e-9
    assert abs(extent.bounds[3] - 200.0) < 1e-9
