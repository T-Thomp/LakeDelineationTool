"""When US is off-domain but a DS outlet is delineated, keep the real outlet."""

import os

import geopandas as gpd
import pytest
from shapely.geometry import LineString, Point, box


@pytest.fixture(scope="module", autouse=True)
def _study_settings(tmp_path_factory):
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


def test_off_domain_helper_still_flags_us_edge_crossing():
    """US off-domain can still yield a boundary point even when DS continues.

    Callers must prefer a real delineated outlet when one exists.
    """
    from utilities import off_domain_boundary_outlet

    domain = box(0, 0, 100, 100)
    # Upstream of the lake sits west of the domain; the outlet end is inside.
    lake = box(-20, 40, 80, 60)
    streams = gpd.GeoDataFrame(
        {
            "LINKNO": [10, 20],
            "DSLINKNO": [20, 30],
            "DOUTEND": [60.0, 30.0],
            "geometry": [
                LineString([(0, 50), (40, 50)]),
                LineString([(40, 50), (70, 50)]),
            ],
        }
    )

    found = off_domain_boundary_outlet(lake, domain, streams)
    assert found is not None
    _point, link, exits = found
    assert link == 10
    assert 10 in exits


def test_combining_basins_keeps_real_outlet_when_us_off_domain(tmp_path, capsys, monkeypatch):
    try:
        import combiningBasins
    except (FileNotFoundError, ImportError) as exc:
        pytest.skip(str(exc))

    crs = "EPSG:32612"
    lake_id = 42
    real_outlet_link = 20
    boundary_link = 10

    basins = gpd.GeoDataFrame(
        {"DN": [boundary_link, real_outlet_link]},
        geometry=[
            box(0, 40, 40, 60),
            box(40, 40, 80, 60),
        ],
        crs=crs,
    )
    streams = gpd.GeoDataFrame(
        {
            "LINKNO": [boundary_link, real_outlet_link],
            "DSLINKNO": [real_outlet_link, -1],
            "DOUTEND": [60.0, 30.0],
            "DSContArea": [500.0, 800.0],
            "USContArea": [500.0, 800.0],
            "strmOrder": [2, 2],
            "Magnitude": [1, 1],
            "Length": [40.0, 30.0],
        },
        geometry=[
            LineString([(0, 50), (40, 50)]),
            LineString([(40, 50), (70, 50)]),
        ],
        crs=crs,
    )
    lakes = gpd.GeoDataFrame(
        {
            "Hylak_id": [lake_id],
            "Lake_area": [1.0],
            "Lake_type": [2],
        },
        geometry=[box(-20, 40, 75, 60)],
        crs=crs,
    )
    # Delineated DS outlet at the real lake exit (not the US domain edge).
    outlets = gpd.GeoDataFrame(
        {
            "name": [f"Lake_{lake_id}"],
            "point_type": ["outflow"],
        },
        geometry=[Point(70, 50)],
        crs=crs,
    )
    gauges = gpd.GeoDataFrame(
        {"STATION_NUMBER": ["05AB001"]},
        geometry=[Point(10, 10)],
        crs=crs,
    )

    paths = {}
    for name, frame in (
        ("basins", basins),
        ("streams", streams),
        ("lakes", lakes),
        ("intersection", outlets),
        ("gauges", gauges),
    ):
        path = tmp_path / f"{name}.shp"
        frame.to_file(path)
        paths[name] = str(path)

    domain = tmp_path / "pass1_basins.shp"
    gpd.GeoDataFrame(geometry=[box(0, 0, 100, 100)], crs=crs).to_file(domain)

    merged_basins = tmp_path / "basins_merged.shp"
    merged_streams = tmp_path / "streams_merged.shp"
    monkeypatch.setattr(combiningBasins, "OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(combiningBasins, "WORKING_BASINS_MERGED", merged_basins)
    monkeypatch.setattr(combiningBasins, "WORKING_STREAMS_MERGED", merged_streams)
    monkeypatch.setattr(combiningBasins, "PASS1_BASINS", domain)
    monkeypatch.setattr(combiningBasins, "PASS3_WATERSHEDS_TIF", tmp_path / "missing.tif")
    monkeypatch.setattr(combiningBasins, "OVERRIDES_CSV", str(tmp_path / "no-overrides.csv"))
    monkeypatch.setattr(combiningBasins, "ensure_output_dirs", lambda: None)
    monkeypatch.setattr(
        combiningBasins,
        "off_domain_boundary_outlet",
        lambda *_args, **_kwargs: (Point(0, 50), boundary_link, {boundary_link}),
    )

    combiningBasins.process_reservoir_basins(paths)

    basins_out = gpd.read_file(merged_basins)
    lake_rows = basins_out[basins_out["is_lake"] == 1]
    assert len(lake_rows) == 1
    assert int(lake_rows.iloc[0]["DN"]) == real_outlet_link
    assert int(lake_rows.iloc[0]["DN"]) != boundary_link

    message = capsys.readouterr().out
    assert "delineated outlet was found" in message
    assert "keeping the real outflow" in message
