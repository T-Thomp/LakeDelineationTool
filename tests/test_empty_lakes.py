"""A lake shapefile with no features should warn and exit cleanly."""

import os

import geopandas as gpd
import pandas as pd
import pytest
from shapely.geometry import LineString, Point, box

from utilities import export_shapefile, has_lake_features


@pytest.fixture(scope="module", autouse=True)
def _study_settings(tmp_path_factory):
    """pipeline_paths reads study_settings.py as soon as a script is imported."""
    folder = tmp_path_factory.mktemp("study")
    settings = folder / "study_settings.py"
    settings.write_text(
        "\n".join([
            "LAKE_DELINEATION_ROOT = None",
            "INPUT_DEM = 'dem.tif'",
            "INPUT_LAKES = 'lakes.shp'",
            "INPUT_GAUGES = [{'name': 'HYDAT', 'path': 'Hydat.sqlite3'}]",
            "",
        ]),
        encoding="utf-8",
    )
    previous = os.environ.get("LAKE_DELINEATION_SETTINGS")
    os.environ["LAKE_DELINEATION_SETTINGS"] = str(settings)
    yield
    if previous is None:
        os.environ.pop("LAKE_DELINEATION_SETTINGS", None)
    else:
        os.environ["LAKE_DELINEATION_SETTINGS"] = previous


def _empty_lakes(path, crs="EPSG:32612"):
    lakes = gpd.GeoDataFrame(
        {
            "Hylak_id": pd.Series(dtype="int64"),
            "Lake_area": pd.Series(dtype="float64"),
        },
        geometry=gpd.GeoSeries([], crs=crs),
        crs=crs,
    )
    export_shapefile(lakes, path, geometry_type="Polygon")
    return path


def test_has_lake_features_rejects_an_empty_layer():
    empty = gpd.GeoDataFrame(geometry=gpd.GeoSeries([], crs="EPSG:32612"), crs="EPSG:32612")
    blank = gpd.GeoDataFrame(geometry=[None], crs="EPSG:32612")
    polygon = gpd.GeoDataFrame(
        geometry=[box(0, 0, 10, 10)],
        crs="EPSG:32612",
    )
    assert has_lake_features(None) is False
    assert has_lake_features(empty) is False
    assert has_lake_features(blank) is False
    assert has_lake_features(polygon) is True


def test_empty_shapefile_round_trip(tmp_path):
    path = _empty_lakes(tmp_path / "lakes.shp")
    loaded = gpd.read_file(path)
    assert loaded.empty
    assert loaded.crs is not None
    assert has_lake_features(loaded) is False


def test_condition_lakes_copies_flow_directions_and_stops(tmp_path, capsys):
    gdal = pytest.importorskip("osgeo.gdal")
    osr = pytest.importorskip("osgeo.osr")
    numpy = pytest.importorskip("numpy")
    try:
        from conditionLakes import SerialComm, process_raster_reservoir_routing
    except (FileNotFoundError, ImportError) as exc:
        pytest.skip(str(exc))

    fdr = tmp_path / "fdr.tif"
    output = tmp_path / "fdr_lakes.tif"
    gdal.UseExceptions()
    dataset = gdal.GetDriverByName("GTiff").Create(str(fdr), 2, 2, 1, gdal.GDT_Byte)
    dataset.SetGeoTransform((500000.0, 30.0, 0.0, 5700000.0, 0.0, -30.0))
    spatial = osr.SpatialReference()
    spatial.ImportFromEPSG(32612)
    dataset.SetProjection(spatial.ExportToWkt())
    dataset.GetRasterBand(1).WriteArray(numpy.array([[1, 2], [3, 4]], dtype="uint8"))
    dataset = None

    process_raster_reservoir_routing(
        fdr_raster_path=str(fdr),
        src_raster_path=str(fdr),
        accum_raster_path=str(fdr),
        w_raster_path=str(fdr),
        streams_vector_path=str(tmp_path / "streams.shp"),
        lakes_vector_path=str(_empty_lakes(tmp_path / "lakes.shp")),
        gauges_vector_path=str(tmp_path / "gauges.shp"),
        overrides_csv_path=str(tmp_path / "overrides.csv"),
        output_fdr_path=str(output),
        comm=SerialComm(),
        mode="full",
    )

    copied = gdal.Open(str(output))
    assert copied.GetRasterBand(1).ReadAsArray().tolist() == [[1, 2], [3, 4]]
    copied = None
    message = capsys.readouterr().out
    assert "WARNING:" in message
    assert "Stopping lake conditioning." in message


def test_pour_points_keep_gauges_when_there_are_no_lakes(tmp_path, capsys):
    try:
        from pourPointsPass2 import extract_reservoir_io_points
    except (FileNotFoundError, ImportError) as exc:
        pytest.skip(str(exc))

    crs = "EPSG:32612"
    streams = gpd.GeoDataFrame(
        geometry=[LineString([(0, 0), (100, 0)])],
        crs=crs,
    )
    gauges = gpd.GeoDataFrame(
        {"STATION_NUMBER": ["05AB001"]},
        geometry=[Point(50, 0)],
        crs=crs,
    )
    streams_path = tmp_path / "streams.shp"
    gauges_path = tmp_path / "gauges.shp"
    streams.to_file(streams_path)
    gauges.to_file(gauges_path)

    output = tmp_path / "pour_points.shp"
    nodes = tmp_path / "reservoir_io_nodes.shp"
    extract_reservoir_io_points({
        "river": str(streams_path),
        "lakes": str(_empty_lakes(tmp_path / "lakes.shp", crs)),
        "gauges": str(gauges_path),
        "out_lake_nodes": str(nodes),
        "out": str(output),
    })

    pour_points = gpd.read_file(output)
    assert list(pour_points["point_type"]) == ["gauge"]
    assert pour_points.iloc[0]["name"] == "05AB001"
    assert gpd.read_file(nodes).empty
    assert "Skipping lake pour points." in capsys.readouterr().out


def test_condition_streams_ignores_an_empty_lake_file(tmp_path, capsys):
    try:
        from conditionStreams import load_lakes
    except (FileNotFoundError, ImportError) as exc:
        pytest.skip(str(exc))

    assert load_lakes(_empty_lakes(tmp_path / "lakes.shp"), "EPSG:32612") is None
    assert "Lake cells will not be protected." in capsys.readouterr().out


def test_combining_basins_writes_unmerged_fabric(tmp_path, capsys, monkeypatch):
    try:
        import combiningBasins
    except (FileNotFoundError, ImportError) as exc:
        pytest.skip(str(exc))

    crs = "EPSG:32612"
    basin = gpd.GeoDataFrame(
        {"DN": [1]},
        geometry=[box(0, 0, 100, 100)],
        crs=crs,
    )
    streams = gpd.GeoDataFrame(
        {
            "LINKNO": [1],
            "DSLINKNO": [-1],
            "DOUTEND": [0.0],
            "DSContArea": [1000.0],
            "USContArea": [1000.0],
            "strmOrder": [1],
            "Magnitude": [1],
            "Length": [100.0],
        },
        geometry=[LineString([(0, 50), (100, 50)])],
        crs=crs,
    )
    outlets = gpd.GeoDataFrame(
        {"name": ["Gauge_1"], "point_type": ["gauge"]},
        geometry=[Point(100, 50)],
        crs=crs,
    )
    gauges = gpd.GeoDataFrame(
        {"STATION_NUMBER": ["05AB001"]},
        geometry=[Point(40, 40)],
        crs=crs,
    )
    paths = {}
    for name, frame in (
        ("basins", basin),
        ("streams", streams),
        ("intersection", outlets),
        ("gauges", gauges),
    ):
        path = tmp_path / f"{name}.shp"
        frame.to_file(path)
        paths[name] = str(path)
    paths["lakes"] = str(_empty_lakes(tmp_path / "lakes.shp", crs))
    domain = tmp_path / "pass1_basins.shp"
    basin.to_file(domain)

    merged_basins = tmp_path / "basins_merged.shp"
    merged_streams = tmp_path / "streams_merged.shp"
    monkeypatch.setattr(combiningBasins, "OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(combiningBasins, "WORKING_BASINS_MERGED", merged_basins)
    monkeypatch.setattr(combiningBasins, "WORKING_STREAMS_MERGED", merged_streams)
    monkeypatch.setattr(combiningBasins, "PASS1_BASINS", domain)
    monkeypatch.setattr(combiningBasins, "PASS3_WATERSHEDS_TIF", tmp_path / "missing.tif")
    monkeypatch.setattr(combiningBasins, "OVERRIDES_CSV", str(tmp_path / "no-overrides.csv"))
    monkeypatch.setattr(combiningBasins, "ensure_output_dirs", lambda: None)

    combiningBasins.process_reservoir_basins(paths)

    basins_out = gpd.read_file(merged_basins)
    streams_out = gpd.read_file(merged_streams)
    assert len(basins_out) == 1
    assert int(basins_out.iloc[0]["DN"]) == 1
    assert int(basins_out.iloc[0]["is_lake"]) == 0
    assert len(streams_out) == 1
    assert "Skipping lake merges." in capsys.readouterr().out
