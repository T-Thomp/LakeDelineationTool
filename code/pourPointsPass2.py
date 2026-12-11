import argparse
import os
from pathlib import Path

import study_cli

if __name__ == "__main__":
    study_cli.apply_settings_arg()

import numpy as np
import pandas as pd
import geopandas as gpd
from shapely.geometry import Point
from scipy.ndimage import binary_erosion

from pipeline_paths import (
    FDR_CENTERLINE,
    FINAL_POUR_POINTS,
    LAKE_ID_COLUMN,
    PASS1_BASINS,
    PASS2_STREAMS,
    PASS2_WATERSHEDS_TIF,
    PREP_GAUGES,
    PREP_LAKES,
    PREP_RESERVOIR_IO_NODES,
    TAUDEM_D8,
    ensure_output_dirs,
)
from utilities import (
    export_shapefile,
    has_lake_features,
    off_domain_boundary_outlet,
    strip_point_join_artifacts,
    warn_no_lakes,
)

# GDAL is imported only when lake polygons are present. A basin with no lakes
# writes gauge pour points and does not open the flow-direction rasters.

def load_gauges(gauges_path, target_crs):
    """Load gauge points, or return an empty frame if the file is missing."""
    if not os.path.exists(gauges_path):
        print(
            f"No gauge file found at {gauges_path}; "
            "skipping gauge pour points."
        )
        return gpd.GeoDataFrame(columns=['name', 'point_type', 'geometry'], crs=target_crs)
    return strip_point_join_artifacts(gpd.read_file(gauges_path))


def build_vector_lookup_tables(streams_path):
    """
    Pre-builds dictionaries for fast tracking of stream relationships
    using the vector stream network network attributes.
    """
    print("Pre-building vector attribute lookup maps...")
    gdf = gpd.read_file(streams_path)
    wsno_to_link = dict(zip(gdf['WSNO'], gdf['LINKNO']))
    link_to_downstream = dict(zip(gdf['LINKNO'], gdf['DSLINKNO']))
    return wsno_to_link, link_to_downstream

def get_d8_offset(fdr_val):
    """Maps TauDEM D8 flow codes to (delta_row, delta_col) offsets."""
    D8_OFFSETS = {
        1: (0, 1),   # East
        2: (-1, 1),  # Northeast
        3: (-1, 0),  # North
        4: (-1, -1), # Northwest
        5: (0, -1),  # West
        6: (1, -1),  # Southwest
        7: (1, 0),   # South
        8: (1, 1)    # Southeast
    }
    return D8_OFFSETS.get(int(fdr_val), (0, 0))

# TauDEM reverse checking mapping for neighbor-to-cell inflow validation
REVERSE_D8 = {
    (0, 1): 5,   # Neighbor is East, must flow West
    (-1, 1): 6,  # Neighbor is NE, must flow SW
    (-1, 0): 7,  # Neighbor is North, must flow South
    (-1, -1): 8, # Neighbor is NW, must flow SE
    (0, -1): 1,  # Neighbor is West, must flow East
    (1, -1): 2,  # Neighbor is SW, must flow NE
    (1, 0): 3,   # Neighbor is South, must flow North
    (1, 1): 4    # Neighbor is SE, must flow NW
}

def _empty_pour_points(crs):
    return gpd.GeoDataFrame(columns=["name", "point_type", "geometry"], crs=crs)


def _export_pour_points(paths, streams_gdf, lake_pts, gauges):
    """Write lake nodes and the pour-point file used by TauDEM Pass 3."""
    print("\n[4/5] Formatting and writing internal lake network features...")
    os.makedirs(os.path.dirname(paths["out_lake_nodes"]), exist_ok=True)
    export_shapefile(
        strip_point_join_artifacts(lake_pts),
        paths["out_lake_nodes"],
        geometry_type="Point",
    )
    print(f"  -> Successfully saved pure reservoir node intersections to: {paths['out_lake_nodes']}")

    if gauges.empty:
        export_gdf = lake_pts
    else:
        for col in ("STATION_NO", "STATION_NU", "STATION_NUMBER", "STATION_NM", "STATION_NA", "STATION_NAME"):
            if col in gauges.columns:
                gauge_col = col
                break
        else:
            gauge_col = "STATION_NAME"
        gauge_pts = gauges.rename(columns={gauge_col: "name"}).copy()
        gauge_pts["point_type"] = "gauge"
        gauge_pts = gauge_pts[["name", "point_type", "geometry"]]

        if gauge_pts.crs != streams_gdf.crs:
            gauge_pts = gauge_pts.to_crs(streams_gdf.crs)

        export_gdf = gpd.GeoDataFrame(
            pd.concat([lake_pts, gauge_pts], ignore_index=True), crs=streams_gdf.crs,
        )

    print("\n[5/5] Merging hydrologic layers and creating final master shapefile...")
    os.makedirs(os.path.dirname(paths["out"]), exist_ok=True)
    export_shapefile(
        strip_point_join_artifacts(export_gdf),
        paths["out"],
        geometry_type="Point",
    )
    print("\n" + "=" * 40 + "\nFINISH: Processing complete.\n" + "=" * 40)


def extract_reservoir_io_points(paths):
    print("\n" + "="*40 + "\nTAUDEM RASTER POUR POINT EXTRACTION\n" + "="*40)
    
    # [1/5] Coordinate System & Data Setup
    print("\n[1/5] Loading datasets (Vectors & Rasters)...")
    streams_gdf = gpd.read_file(paths["river"])
    lakes = gpd.read_file(paths["lakes"])
    gauges = load_gauges(paths["gauges"], streams_gdf.crs)
    if not has_lake_features(lakes):
        warn_no_lakes(paths["lakes"], "Skipping lake pour points.")
        _export_pour_points(paths, streams_gdf, _empty_pour_points(streams_gdf.crs), gauges)
        return

    from osgeo import gdal, ogr, osr

    gdal.UseExceptions()
    target_crs_wkt = streams_gdf.crs.to_wkt()
    wsno_to_link, link_to_downstream = build_vector_lookup_tables(paths["river"])

    ds_fdr = gdal.Open(paths["fdr"])
    ds_src = gdal.Open(paths["stream"])
    ds_w   = gdal.Open(paths["w_raster"])
    ds_fac = gdal.Open(paths["fac"]) 
    
    fdr_band = ds_fdr.GetRasterBand(1)
    src_band = ds_src.GetRasterBand(1)
    w_band   = ds_w.GetRasterBand(1)
    fac_band = ds_fac.GetRasterBand(1)
    
    gt = ds_fdr.GetGeoTransform()
    inv_gt = gdal.InvGeoTransform(gt)
    raster_proj = ds_fdr.GetProjection()
    
    lakes = lakes.to_crs(raster_proj)
    streams_on_raster = streams_gdf.to_crs(raster_proj)
    geofabric = gpd.read_file(PASS1_BASINS).to_crs(raster_proj)
    geofabric_domain = geofabric.geometry.union_all()

    src_srs = osr.SpatialReference()
    src_srs.ImportFromWkt(raster_proj)
    
    tgt_srs = osr.SpatialReference()
    tgt_srs.ImportFromWkt(target_crs_wkt)
    
    src_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    tgt_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    
    raster_to_stream_transform = osr.CoordinateTransformation(src_srs, tgt_srs)

    final_lake_records = []
    printed_trace_step = False
    placed_boundary_outlets = set()
    lake_unions = {
        str(lake_id).strip(): group.geometry.union_all()
        for lake_id, group in lakes.groupby(LAKE_ID_COLUMN)
    } if LAKE_ID_COLUMN in lakes.columns else {}

    # [2/5] Processing Boundary Intersections & Localized Graph Logic
    print("\n[2/5] Identifying and filtering candidate points...")
    for idx, lake in lakes.iterrows():
        lake_id = str(lake.get(LAKE_ID_COLUMN, idx)).strip()
        geom = lake.geometry
        
        min_x, min_y, max_x, max_y = geom.bounds
        px_min, py_max = gdal.ApplyGeoTransform(inv_gt, min_x, min_y)
        px_max, py_min = gdal.ApplyGeoTransform(inv_gt, max_x, max_y)
        
        raw_xoff = int(np.floor(min(px_min, px_max)))
        raw_yoff = int(np.floor(min(py_min, py_max)))
        raw_xsize = int(np.ceil(max(px_min, px_max)) - raw_xoff) + 1
        raw_ysize = int(np.ceil(max(py_min, py_max)) - raw_yoff) + 1
        
        PADDING = 6  
        xoff = max(0, raw_xoff - PADDING)
        yoff = max(0, raw_yoff - PADDING)
        
        xsize = min(ds_fdr.RasterXSize - xoff, raw_xsize + (raw_xoff - xoff) + PADDING)
        ysize = min(ds_fdr.RasterYSize - yoff, raw_ysize + (raw_yoff - yoff) + PADDING)
        
        if xsize <= 0 or ysize <= 0:
            continue
            
        fdr_win = fdr_band.ReadAsArray(xoff, yoff, xsize, ysize)
        src_win = src_band.ReadAsArray(xoff, yoff, xsize, ysize)
        w_win   = w_band.ReadAsArray(xoff, yoff, xsize, ysize)
        fac_win = fac_band.ReadAsArray(xoff, yoff, xsize, ysize)
        
        # Build local lake mask using an in-memory dataset
        mem_driver = gdal.GetDriverByName('MEM')
        mem_ds = mem_driver.Create('', xsize, ysize, 1, gdal.GDT_Byte)
        mem_ds.SetGeoTransform([gt[0] + xoff*gt[1], gt[1], gt[2], gt[3] + yoff*gt[5], gt[4], gt[5]])
        
        ogr_ds = ogr.GetDriverByName('Memory').CreateDataSource('wrk')
        srs = osr.SpatialReference()
        srs.ImportFromWkt(raster_proj)
        ogr_lyr = ogr_ds.CreateLayer('poly', srs, geom_type=ogr.wkbPolygon)
        feat = ogr.Feature(ogr_lyr.GetLayerDefn())
        feat.SetGeometry(ogr.CreateGeometryFromWkt(geom.wkt))
        ogr_lyr.CreateFeature(feat)
        
        gdal.RasterizeLayer(mem_ds, [1], ogr_lyr, burn_values=[1], options=["ALL_TOUCHED=TRUE"])
        lake_mask = mem_ds.GetRasterBand(1).ReadAsArray()
        mem_ds = None; ogr_ds = None
        
        # Binary erosion extracts a perfect 1-pixel perimeter ring
        eroded_mask = binary_erosion(lake_mask.astype(bool), structure=np.ones((3,3), dtype=bool))
        boundary_mask = (lake_mask == 1) & (~eroded_mask)
        
        boundary_pixels = np.argwhere(boundary_mask == 1)
        
        candidate_outflows = []
        inflow_candidates = []
        
        # Evaluate preliminary intersection points against direct D8 directional logic
        for r, c in boundary_pixels:
            if src_win[r, c] != 1:
                continue
                
            basin_id = w_win[r, c]
            link_no = wsno_to_link.get(basin_id, -1)
            if link_no == -1:
                continue
                
            # 1. OUTLET FILTERING: Check exactly 1 cell downstream via D8
            fdr_val = fdr_win[r, c]
            dr, dc = get_d8_offset(fdr_val)
            ds_r, ds_c = r + dr, c + dc
            
            if 0 <= ds_r < ysize and 0 <= ds_c < xsize:
                # If the immediate next downstream cell is outside the lake, save as a temporary candidate
                if lake_mask[ds_r, ds_c] == 0:
                    out_node = {'win_rc': (r, c), 'link_no': link_no, 'fac': fac_win[r, c]}
                    candidate_outflows.append(out_node)
            
            # 2. INFLOW FILTERING: Check if a neighboring external stream is flowing into it
            for (nbr_dr, nbr_dc), required_fdr in REVERSE_D8.items():
                nbr_r, nbr_c = r + nbr_dr, c + nbr_dc
                if 0 <= nbr_r < ysize and 0 <= nbr_c < xsize:
                    if (src_win[nbr_r, nbr_c] == 1 and 
                        lake_mask[nbr_r, nbr_c] == 0 and 
                        fdr_win[nbr_r, nbr_c] == required_fdr):
                        
                        inflow_candidates.append({'win_rc': (r, c), 'link_no': link_no, 'fac': fac_win[r, c]})
                        break 

        # =====================================================================
        # [3/5] Upstream/Downstream Network Tracing & Resolution
        # =====================================================================
        if not printed_trace_step:
            print("\n[3/5] Tracing inflow and outflow links...")
            printed_trace_step = True
        
        # --- 3.1 INFLOW RESOLUTION (Most Upstream Only) ---
        final_inflows = []
        for cand in inflow_candidates:
            is_farthest_us = True
            current_link = cand['link_no']
            
            for other in inflow_candidates:
                if other['link_no'] == current_link:
                    continue
                
                # Trace from the "other" candidate downwards to see if it leads to our current link
                trace_link = link_to_downstream.get(other['link_no'], -1)
                while trace_link != -1:
                    if trace_link == current_link:
                        is_farthest_us = False  # The other candidate is located upstream of this one
                        break
                    trace_link = link_to_downstream.get(trace_link, -1)
                if not is_farthest_us:
                    break
                    
            if is_farthest_us:
                # Keep the lowest accumulation cell if multiple boundary pixels match the same entry LINKNO
                same_link_cands = [i for i in inflow_candidates if i['link_no'] == current_link]
                best_us = min(same_link_cands, key=lambda x: x['fac'])
                if best_us not in final_inflows:
                    final_inflows.append(best_us)

        # --- 3.2 OUTFLOW RESOLUTION (Most Downstream Only) ---
        final_outflows = []
        
        # Deduplicate candidates sharing the exact same link first (trusting higher flow accumulation)
        unique_link_outflows = {}
        for out in candidate_outflows:
            lnk = out['link_no']
            if lnk not in unique_link_outflows or out['fac'] > unique_link_outflows[lnk]['fac']:
                unique_link_outflows[lnk] = out
        
        outflow_candidates = list(unique_link_outflows.values())
        
        # Trace downstream to drop any upper reservoir loop breakthroughs
        for cand in outflow_candidates:
            is_farthest_ds = True
            current_link = cand['link_no']
            
            for other in outflow_candidates:
                if other['win_rc'] == cand['win_rc']:
                    continue
                
                # Trace DOWNSTREAM from our current candidate. 
                # If it eventually hits the 'other' candidate's link, then
                # OUR current candidate is located upstream and must be discarded.
                trace_link = link_to_downstream.get(current_link, -1)
                while trace_link != -1:
                    if trace_link == other['link_no']:
                        is_farthest_ds = False # Current cand drains INTO the other cand; current is upstream!
                        break
                    trace_link = link_to_downstream.get(trace_link, -1)
                    
                if not is_farthest_ds:
                    break
                    
            if is_farthest_ds:
                final_outflows.append(cand)

        # --- 3.3 SAME-CELL CONFLICT RESOLUTION ---
        outflow_cells = {out['win_rc'] for out in final_outflows}
        resolved_inflows = []
        
        for inf in final_inflows:
            inf_rc = inf['win_rc']
            if inf_rc in outflow_cells:
                r_conf, c_conf = inf_rc
                moved_upstream = False
                
                # Relocate the inflow point 1 cell upstream outside of the reservoir block
                for (dr, dc), required_val in REVERSE_D8.items():
                    nbr_r, nbr_c = r_conf + dr, c_conf + dc
                    if 0 <= nbr_r < ysize and 0 <= nbr_c < xsize:
                        if (src_win[nbr_r, nbr_c] == 1 and 
                            lake_mask[nbr_r, nbr_c] == 0 and 
                            fdr_win[nbr_r, nbr_c] == required_val):
                            
                            inf['win_rc'] = (nbr_r, nbr_c)
                            inf['link_no'] = wsno_to_link.get(w_win[nbr_r, nbr_c], -1)
                            resolved_inflows.append(inf)
                            moved_upstream = True
                            break
                if not moved_upstream:
                    resolved_inflows.append(inf) 
            else:
                resolved_inflows.append(inf)

        # Boundary fallback only when the lake leaves the domain and no real DS outlet
        # was delineated (e.g. outlet itself is off-domain). If US is off-domain but the
        # DS outlet is on-domain, keep the delineated outflow and skip the edge point.
        full_geom = lake_unions.get(lake_id, geom)
        boundary_outlet = off_domain_boundary_outlet(full_geom, geofabric_domain, streams_on_raster)
        if boundary_outlet is not None and not final_outflows:
            if lake_id not in placed_boundary_outlets:
                placed_boundary_outlets.add(lake_id)
                print(
                    f"Warning: lake {lake_id} is off the geofabric domain. "
                    "Outlet set to the center of the lake on the domain boundary."
                )
                outlet_point, _terminal_link, _exit_links = boundary_outlet
                transformed_pt = raster_to_stream_transform.TransformPoint(outlet_point.x, outlet_point.y)
                final_lake_records.append({
                    'lake_id': lake_id, 'flow_type': 'outflow', 'geometry': Point(transformed_pt[0], transformed_pt[1])
                })
        elif boundary_outlet is not None and final_outflows and lake_id not in placed_boundary_outlets:
            placed_boundary_outlets.add(lake_id)
            print(
                f"Lake {lake_id} crosses the geofabric domain edge, "
                "but a delineated outlet was found; keeping the real outflow."
            )

        # Save Projected Records using cell-centering offsets (+0.5)
        for out in final_outflows:
            r, c = out['win_rc']
            gx_raster = gt[0] + (xoff + c + 0.5) * gt[1] + (yoff + r + 0.5) * gt[2]
            gy_raster = gt[3] + (xoff + c + 0.5) * gt[4] + (yoff + r + 0.5) * gt[5]
            transformed_pt = raster_to_stream_transform.TransformPoint(gx_raster, gy_raster)
            final_lake_records.append({
                'lake_id': lake_id, 'flow_type': 'outflow', 'geometry': Point(transformed_pt[0], transformed_pt[1])
            })
            
        for inf in resolved_inflows:
            r, c = inf['win_rc']
            gx_raster = gt[0] + (xoff + c + 0.5) * gt[1] + (yoff + r + 0.5) * gt[2]
            gy_raster = gt[3] + (xoff + c + 0.5) * gt[4] + (yoff + r + 0.5) * gt[5]
            transformed_pt = raster_to_stream_transform.TransformPoint(gx_raster, gy_raster)
            final_lake_records.append({
                'lake_id': lake_id, 'flow_type': 'inflow', 'geometry': Point(transformed_pt[0], transformed_pt[1])
            })

    # Close raster datasets safely
    ds_fdr = None; ds_src = None; ds_w = None; ds_fac = None

    if final_lake_records:
        lake_pts = gpd.GeoDataFrame(final_lake_records, crs=streams_gdf.crs)
        lake_pts["name"] = "Lake_" + lake_pts["lake_id"].astype(str)
        lake_pts = lake_pts.rename(columns={"flow_type": "point_type"})[["name", "point_type", "geometry"]]
    else:
        lake_pts = _empty_pour_points(streams_gdf.crs)
    _export_pour_points(paths, streams_gdf, lake_pts, gauges)


# =====================================================================
# RUNNING THE FUNCTION PART
# =====================================================================
if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Place lake inflow, outflow, and gauge pour points.",
    )
    study_cli.add_settings_argument(parser)
    parser.add_argument("--streams", type=Path, help="Pass 2 stream network.")
    parser.add_argument("--lakes", type=Path, help="Filtered lake polygons.")
    parser.add_argument("--gauges", type=Path, help="Gauge points.")
    parser.add_argument("--fdr", type=Path, help="Lake-conditioned flow-direction raster.")
    parser.add_argument("--src", type=Path, help="Stream-source raster.")
    parser.add_argument("--watersheds", type=Path, help="Pass 2 watershed raster.")
    parser.add_argument("--ad8", type=Path, help="Contributing-area raster.")
    parser.add_argument("--output", type=Path, help="Pour-point shapefile.")
    args = parser.parse_args()

    ensure_output_dirs()
    d8 = TAUDEM_D8
    input_paths = {
        "river": str(args.streams or PASS2_STREAMS),
        "lakes": str(args.lakes or PREP_LAKES),
        "gauges": str(args.gauges or PREP_GAUGES),
        "fdr": str(args.fdr or FDR_CENTERLINE),
        "stream": str(args.src or (d8 / "stream-network_elv-src.tif")),
        "w_raster": str(args.watersheds or PASS2_WATERSHEDS_TIF),
        "fac": str(args.ad8 or (d8 / "stream-network_elv-ad8.tif")),
        "out_lake_nodes": str(PREP_RESERVOIR_IO_NODES),
        "out": str(args.output or FINAL_POUR_POINTS),
    }
    print(f"streams:    {input_paths['river']}")
    print(f"lakes:      {input_paths['lakes']}")
    print(f"gauges:     {input_paths['gauges']}")
    print(f"fdr:        {input_paths['fdr']}")
    print(f"output:     {input_paths['out']}")

    extract_reservoir_io_points(input_paths)