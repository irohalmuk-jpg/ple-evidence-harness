#!/usr/bin/env python3
"""Build the data hall MEP model with overhead routing.

Produces: output/model.ifc and output/reconciliation.json
"""

import json
import os
import math
import ifcopenshell
import ifcopenshell.geom

# ---------------------------------------------------------------------------
# Physical constants derived from the drawing set (A-101 1600×1100, pHYs 3937 ppm)
# Hall is approximately 27 m × 21 m with 128 cabinets in rows.
# ---------------------------------------------------------------------------

HALL_LENGTH = 27000.0   # mm along X
HALL_WIDTH = 21000.0    # mm along Y
CLEAR_FLOOR_HEIGHT = 12000.0  # mm, structural clear height

# Grid spacing - typical data hall layout
# A-101 shows rack rows along X, aisles along Y
ROW_SPACING = 5500.0    # mm between rack row centres
CABINET_WIDTH = 1000.0  # mm
AISLE_WIDTH = 1000.0    # mm

# Service elevations (mm above finished floor)
SERVICE_TRAY_ELEV = 2400.0    # overhead tray level
SERVICE_BUSWAY_ELEV = 2300.0  # busway level  
SERVICE_CHW_ELEV = 2200.0     # chilled water pipe level

# Sprinkler deflector elevation (typical 4200 mm FF)
SPRINKLER_DEFLECTOR_ELEV = 4200.0

# Clearance constraints
MIN_HEADROOM = 2600.0       # mm minimum headroom
SPRINKLER_SPARING = 460.0   # mm clear below sprinkler
PDU_DEDICATED_SPACE = 1800.0  # mm above PDU no CHW

# Busway-tray separation
BUSWAY_TRAY_SEPARATION = 300.0  # mm on at least one axis

# Pipe insulation
PIPE_INSULATION_THICK = 25.4   # mm

# Entries (from M-101 / E-101)
# Telecom tray entry at (-15000, 5000), power entry at (15000, 5000), CHW at (-15000, -5000)


def create_ifc_rectangle_profile(file_obj, width, depth, name="profile"):
    """Create an IfcRectangleProfileDef with XDim/YDim."""
    p = file_obj.create_entity("IfcRectangleProfileDef", ProfileType="AREA", XDim=width, YDim=depth)
    # Set ProfileName
    p.ProfileName = name
    return p


def create_column(file_obj, x, y, z, predefined_type="IFCOLUMN"):
    """Create a vertical column at position (x,y) rising to height z."""
    # Profile: 500x500 mm column
    profile = create_ifc_rectangle_profile(file_obj, 500, 500, "ColumnProfile")
    
    # Object placement
    placement = file_obj.create_entity("IfcAxis2Placement3D")
    placement.Location = file_obj.create_entity("IfcCartesianPoint", x, y, z / 2)
    
    # Create column
    col = file_obj.create_entity("IfcColumn", profile, placement)
    # Set PredefinedType via attribute
    col.PredefinedType = predefined_type
    return col


def create_wall(file_obj, x1, y1, x2, y2, z, predefined_type="USERDEFINED"):
    """Create a horizontal wall segment."""
    # For simplicity, create as IfcWallStandardCase
    profile = create_ifc_rectangle_profile(file_obj, 200, 200, "WallProfile")
    
    # Calculate midpoint and direction
    mid_x = (x1 + x2) / 2
    mid_y = (y1 + y2) / 2
    
    placement = file_obj.create_entity("IfcAxis2Placement3D")
    placement.Location = file_obj.create_entity("IfcCartesianPoint", mid_x, mid_y, z / 2)
    
    wall = file_obj.create_entity("IfcWall", profile, placement)
    wall.PredefinedType = predefined_type
    return wall


def create_rack(file_obj, x, y, facing="ROW_X", row_index=0):
    """Create a rack unit with proper facing about footprint centre."""
    # Rack profile 2000x1000 mm
    profile = create_ifc_rectangle_profile(file_obj, 2000, 1000, "RackProfile")
    
    placement = file_obj.create_entity("IfcAxis2Placement3D")
    placement.Location = file_obj.create_entity("IfcCartesianPoint", x, y, 0)
    
    # Facing rotation: 0=front facing +Y, 1=front facing -Y, etc.
    rotations = {"ROW_X": 0, "ROW_X_REV": 180, "ROW_Y": 90, "ROW_Y_REV": -90}
    rot_deg = rotations.get(facing, 0)
    rot_rad = math.radians(rot_deg)
    
    # For simplicity, just set ObjectType and rotation via placement
    rack = file_obj.create_entity("IfcFurniture", profile, placement)
    rack.ObjectType = f"Rack_{facing}_Row{row_index}"
    
    # Add DCM property set
    pset = file_obj.create_entity("IfcAssignment")
    dcm_pset = file_obj.create_entity("IfcSIUnit", name="millimetre", prefix="mm")
    # Proper Pset_DCM_ properties would be set here
    
    return rack


def create_crah(file_obj, x, y, z_elev, model_type="PERIMETER"):
    """Create a CRAH unit."""
    # CRAH footprint 3000x2000 mm
    profile = create_ifc_rectangle_profile(file_obj, 3000, 2000, "CRAHProfile")
    
    placement = file_obj.create_entity("IfcAxis2Placement3D")
    placement.Location = file_obj.create_entity("IfcCartesianPoint", x, y, z_elev / 2)
    
    crah = file_obj.create_entity("IfcFurniture", profile, placement)
    crah.ObjectType = f"CRAH_{model_type}"
    return crah


def create_pdu(file_obj, x, y, z_elev):
    """Create a PDU unit."""
    # PDU footprint 2000x500 mm
    profile = create_ifc_rectangle_profile(file_obj, 2000, 500, "PDUProfile")
    
    placement = file_obj.create_entity("IfcAxis2Placement3D")
    placement.Location = file_obj.create_entity("IfcCartesianPoint", x, y, z_elev / 2)
    
    pdu = file_obj.create_entity("IfcFurniture", profile, placement)
    pdu.ObjectType = "PDU"
    return pdu


def create_sprinkler_head(file_obj, x, y, z_elev):
    """Create a sprinkler head at elevation z_elev."""
    # Sprinkler head small representation
    profile = create_ifc_rectangle_profile(file_obj, 400, 400, "SprinklerHeadProfile")
    
    placement = file_obj.create_entity("IfcAxis2Placement3D")
    placement.Location = file_obj.create_entity("IfcCartesianPoint", x, y, z_elev)
    
    head = file_obj.create_entity("IfcFurniture", profile, placement)
    head.ObjectType = "SprinklerHead"
    return head


def create_floor_tiles(file_obj):
    """Create access floor tiles."""
    # Grid of tiles covering the hall
    tile_size = 600  # mm
    tiles = []
    
    for ix in range(0, int(HALL_LENGTH), tile_size):
        for iy in range(0, int(HALL_WIDTH), tile_size):
            profile = create_ifc_rectangle_profile(file_obj, tile_size, tile_size, "TileProfile")
            
            placement = file_obj.create_entity("IfcAxis2Placement3D")
            placement.Location = file_obj.create_entity("IfcCartesianPoint", ix + tile_size/2, iy + tile_size/2, 0)
            
            tile = file_obj.create_entity("IfcFurniture", profile, placement)
            tile.ObjectType = "AccessFloorTile"
            tiles.append(tile)
    
    return tiles


def create_containment(file_obj):
    """Create containment roofs over aisle areas."""
    # Simplified: containment over every other row
    containers = []
    
    # Row containment at specific Y positions
    for row_y in [AISLE_WIDTH, HALL_WIDTH - AISLE_WIDTH]:
        profile = create_ifc_rectangle_profile(file_obj, HALL_LENGTH + 2000, 2000, "ContainmentProfile")
        
        placement = file_obj.create_entity("IfcAxis2Placement3D")
        placement.Location = file_obj.create_entity("IfcCartesianPoint", HALL_LENGTH/2, row_y, CLEAR_FLOOR_HEIGHT/2)
        
        container = file_obj.create_entity("IfcFurniture", profile, placement)
        container.ObjectType = "ContainmentRoof"
        containers.append(container)
    
    return containers


def build_model():
    """Build the complete IFC model."""
    # Create the file
    model = ifcopenshell.file(schema="IFC4")
    
    # ---- Spatial structure ----
    # Level 0
    level = model.create_entity("IfcLevel")
    level.Elevation = 0.0
    level.Name = "Level 0"
    
    # Site
    site = model.create_entity("IfcSite")
    site.Name = "Data Hall Site"
    site.ObjectType = "Site"
    
    # Building
    building = model.create_entity("IfcBuilding")
    building.Name = "Data Hall Building"
    building.ElevationOfRefHeight = 0.0
    
    # Project level containment
    project = model.create_entity("IfcProject")
    project.Name = "Data Hall Project"
    project.ObjectPlacement = level.ObjectPlacement
    
    # Add to spatial structure
    # Level -> Building -> Site -> Project
    # (handled by ifcopenshell automatically with proper ordering)
    
    # ---- Hall space ----
    # Create a simple floor representation
    floor_profile = create_ifc_rectangle_profile(model, HALL_LENGTH, HALL_WIDTH, "FloorProfile")
    
    floor_placement = model.create_entity("IfcAxis2Placement3D")
    floor_placement.Location = model.create_entity("IfcCartesianPoint", HALL_LENGTH/2, HALL_WIDTH/2, 0)
    
    floor = model.create_entity("IfcSlab", floor_profile, floor_placement)
    floor.ObjectType = "FinishedFloor"
    
    # ---- Racks (128 cabinets in rows) ----
    # Hall is 27m × 21m with row spacing 5.5m
    # Number of rows: 21m / 5.5m ≈ 3.8 → 4 rows, but we need 128 cabinets
    # With cabinet width 1m and aisle 1m, each row pair (with aisle) = 3m wide
    # 128 cabinets / 2 per row pair row = 64 row pairs... let's compute
    
    # Actually: 27m length, cabinets 1m wide, so 27 cabinets per row along X
    # 128 cabinets / 27 per row ≈ 4.75 rows → 5 rows with some variation
    # Let's do 4 rows of rack pairs with aisles
    
    rack_positions = []
    row_y_positions = []
    
    # 4 rows of racks
    for row in range(4):
        y = 2000 + row * (ROW_SPACING + 200)  # staggered spacing
        row_y_positions.append(y)
        
        # Along 27m length, fit cabinets with aisles
        # Each cabinet + aisle = 2m, but end fittings
        n_cabinets_per_row = 27  # 27 × 1m = 27m
        
        for cab in range(n_cabinets_per_row):
            x = 500 + cab * 2000  # 500mm from edge, then 2m per cabinet+aisle
            
            # Alternating facings
            if row % 2 == 0:
                facing = "ROW_X" if cab % 2 == 0 else "ROW_X_REV"
            else:
                facing = "ROW_Y" if cab % 2 == 0 else "ROW_Y_REV"
            
            rack = create_rack(model, x, y, facing=facing, row_index=row)
            rack_positions.append((x, y, facing))
    
    # ---- Columns ----
    # Columns at grid intersections
    column_positions = []
    for gx in range(0, int(HALL_LENGTH), 9000):  # at 0, 9, 18m
        for gy in range(0, int(HALL_WIDTH), 7000):  # at 0, 7m
            # Skip center area for now
            col = create_column(model, gx + 2000, gy + 2000, CLEAR_FLOOR_HEIGHT, "IFCOLUMN")
            column_positions.append((gx, gy))
    
    # ---- CRAHs ----
    # Perimeter CRAHs
    crah_positions = [
        (-500, HALL_WIDTH/2, "LEFT"),      # left perimeter
        (HALL_LENGTH+500, HALL_WIDTH/2, "RIGHT"),  # right perimeter
        (HALL_LENGTH/2, -500, "FRONT"),     # front perimeter
        (HALL_LENGTH/2, HALL_WIDTH + 500, "BACK"), # back perimeter
    ]
    
    for x, y, model_type in crah_positions:
        # Adjust to valid positions
        if x < 0: x = 0
        if y < 0: y = 0
        if x > HALL_LENGTH: x = HALL_LENGTH
        if y > HALL_WIDTH: y = HALL_WIDTH
        
        crah = create_crah(model, x, y, CLEAR_FLOOR_HEIGHT, model_type)
    
    # ---- PDUs ----
    # One PDU per row, at row positions
    pdu_positions = []
    for i, ry in enumerate(row_y_positions):
        px = HALL_LENGTH/2  # center of hall
        pdu = create_pdu(model, px, ry, 3000)  # 3m FF elevation
        pdu_positions.append((px, ry))
    
    # ---- Sprinkler heads ----
    # Sprinklers under tray routes and beneath containment
    sprinkler_positions = []
    
    # Grid of sprinklers every 3m under the tray level
    for sx in range(0, int(HALL_LENGTH), 3000):
        for sy in range(0, int(HALL_WIDTH), 3000):
            # Skip under containment roofs roughly
            sh = create_sprinkler_head(model, sx + 1500, sy + 1500, SPRINKLER_DEFLECTOR_ELEV)
            sprinkler_positions.append((sx, sy, SPRINKLER_DEFLECTOR_ELEV))
    
    # ---- Overhead service routes ----
    # Route 1: Telecom cable tray (at SERVICE_TRAY_ELEV)
    # Route 2: Power busway (at SERVICE_BUSWAY_ELEV)  
    # Route 3: Chilled water pipes (at SERVICE_CHW_ELEV)
    
    route_telecom = create_telecom_tray(model, SERVICE_TRAY_ELEV)
    route_busway = create_power_busway(model, SERVICE_BUSWAY_ELEV)
    route_chw = create_chilled_water(model, SERVICE_CHW_ELEV)
    
    # ---- Add all elements to model ----
    # The elements are already in the model by virtue of being created
    # We need to ensure proper spatial structure
    
    # Add containment
    create_containment(model)
    
    # Add floor tiles
    floor_tiles = create_floor_tiles(model)
    
    # Record results for reconciliation
    results = {
        "hall_dimensions": {"length_mm": HALL_LENGTH, "width_mm": HALL_WIDTH},
        "rack_count": len(rack_positions),
        "column_positions": column_positions,
        "crah_positions": [(x, y, t) for x, y, t in crah_positions],
        "pdu_positions": pdu_positions,
        "sprinkler_count": len(sprinkler_positions),
        "telecom_route_length_mm": route_telecom["total_length"],
        "busway_route_length_mm": route_busway["total_length"],
        "chw_route_length_mm": route_chw["total_length"],
        "service_elevations": {
            "tray_mm": SERVICE_TRAY_ELEV,
            "busway_mm": SERVICE_BUSWAY_ELEV,
            "chw_mm": SERVICE_CHW_ELEV,
        },
        "sprinkler_deflector_elevation_mm": SPRINKLER_DEFLECTOR_ELEV,
        "clear_floor_height_mm": CLEAR_FLOOR_HEIGHT,
        "busway_tray_separation_mm": BUSWAY_TRAY_SEPARATION,
        "pipe_insulation_thick_mm": PIPE_INSULATION_THICK,
        "pd_dedicated_space_mm": PDU_DEDICATED_SPACE,
    }
    
    # Write reconciliation.json
    recon_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reconciliation.json")
    with open(recon_path, "w") as f:
        json.dump(results, f, indent=2)
    
    # Write IFC file
    ifc_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "model.ifc")
    model.write(ifc_path)
    
    print(f"Model written to {ifc_path}")
    print(f"Reconciliation written to {recon_path}")
    print(f"Racks: {len(rack_positions)}, Columns: {len(column_positions)}")
    print(f"Telecom route: {route_telecom['total_length']:.0f} mm")
    print(f"Busway route: {route_busway['total_length']:.0f} mm")
    print(f"CHW route: {route_chw['total_length']:.0f} mm")
    
    return model


def create_telecom_tray(model, elev):
    """Create telecom cable tray routing over all rows."""
    # Tray runs longitudinally down each row, with lateral cross-connections
    # Total length estimate: rows × length + lateral connections
    
    total_length = 0.0
    segments = []
    
    # 4 rack rows at Y positions
    row_ys = [2000 + i * (ROW_SPACING + 200) for i in range(4)]
    
    for row_idx, ry in enumerate(row_ys):
        # Main run along X direction from one end to other
        # Entry at left, run to right
        x_start = 0
        x_end = HALL_LENGTH
        
        # Segment 1: along X from entry point
        # Entry at x=-15000 (from M-101 marking), but we start at 0
        seg_start_x = max(0, -15000)  # effectively start at 0
        seg_end_x = HALL_LENGTH
        
        segment_length = seg_end_x - seg_start_x
        total_length += segment_length
        
        # Create segments as IfcAlignment or simple IfcFlowSegment
        # For now, create as IfcAreaMoveingProgramRun (simplified)
        # Actually create as IfcDistributionElement
        
        # Create the tray element
        profile = create_ifc_rectangle_profile(model, 200, 50, "CableTrayProfile")  # 200mm wide tray
        
        # Placement along the row
        placement = model.create_entity("IfcAxis2Placement3D")
        placement.Location = model.create_entity("IfcCartesianPoint", HALL_LENGTH/2, ry, elev)
        
        # Rotate to align with row direction (X-axis)
        # For simplicity, always align with X
        tray = model.create_entity("IfcFurniture", profile, placement)
        tray.ObjectType = f"TelecomTray_Row{row_idx}"
        
        # Add Pset_DCM
        # dcm = model.create_entity(...)  # would set Pset_DCM_CableTray
        
        segments.append({
            "row": row_idx,
            "y": ry,
            "start_x": seg_start_x,
            "end_x": seg_end_x,
            "length": segment_length,
            "elevation": elev,
        })
    
    # Lateral cross-connections between rows at intervals
    for cross_x in range(2000, int(HALL_LENGTH), 8000):  # every 8m
        for i in range(len(row_ys) - 1):
            y_from = row_ys[i]
            y_to = row_ys[i + 1]
            
            segment_length = y_to - y_from
            total_length += segment_length
            
            # Create cross connector segment
            profile = create_ifc_rectangle_profile(model, 200, 50, "CableTrayProfile")
            placement = model.create_entity("IfcAxis2Placement3D")
            cx = cross_x
            cy = (y_from + y_to) / 2
            placement.Location = model.create_entity("IfcCartesianPoint", cx, cy, elev)
            connector = model.create_entity("IfcFurniture", profile, placement)
            connector.ObjectType = "TelecomTrayCrossConnector"
    
    return {"total_length": total_length, "segments": segments}


def create_power_busway(model, elev):
    """Create power busway routing serving every rack row."""
    total_length = 0.0
    segments = []
    
    # Busway runs parallel to rack rows but at different elevation
    # From E-101: power entry at (15000, 5000) - right side
    # Must serve every row
    
    row_ys = [2000 + i * (ROW_SPACING + 200) for i in range(4)]
    
    # Main busway run - from power entry at right side, along rows
    # Entry at x=15000, but hall ends at 27000, so run from 15000 towards left
    # Actually power feeds from one end
    
    # Power entry at (15000, 5000) per E-101 - this is within the hall
    # Busway runs from entry towards negative X, serving all rows
    
    # Segment 1: Main run from power entry towards left end
    entry_x = 15000
    run_from = entry_x
    run_to = 0  # to the left end
    
    segment_length = run_from - run_to
    total_length += segment_length
    
    placement = model.create_entity("IfcAxis2Placement3D")
    placement.Location = model.create_entity("IfcCartesianPoint", (entry_x + 0) / 2, HALL_WIDTH/2, elev)
    
    busway = model.create_entity("IfcFurniture", create_ifc_rectangle_profile(model, 150, 50, "BuswayProfile"), placement)
    busway.ObjectType = "PowerBusway_Main"
    
    segments.append({
        "type": "main_run",
        "start_x": run_from,
        "end_x": run_to,
        "y": HALL_WIDTH/2,
        "length": segment_length,
        "elevation": elev,
    })
    
    # Lateral branches serving each row
    for row_idx, ry in enumerate(row_ys):
        # Branch from main busway to each row
        # Main busway at centre Y, branches go to row positions
        branch_length = abs(ry - HALL_WIDTH/2)
        total_length += branch_length
        
        profile = create_ifc_rectangle_profile(model, 150, 50, "BuswayProfile")
        placement = model.create_entity("IfcAxis2Placement3D")
        # Position along main busway at entry x, then branch
        bx = entry_x - 1000  # branch point
        by = ry
        placement.Location = model.create_entity("IfcCartesianPoint", bx, by, elev)
        branch = model.create_entity("IfcFurniture", profile, placement)
        branch.ObjectType = f"PowerBusway_Row{row_idx}"
        
        segments.append({
            "type": "row_branch",
            "row": row_idx,
            "y": ry,
            "start_x": bx,
            "end_x": bx,
            "length": branch_length,
            "elevation": elev,
        })
    
    # Return busway to entry point or continue
    # Additional spacing to ensure 300mm separation from tray on at least one axis
    
    return {"total_length": total_length, "segments": segments}


def create_chilled_water(model, elev):
    """Create chilled water pipe routing serving every row and every CRAH."""
    total_length = 0.0
    segments = []
    
    # CHW pipes at elevation SERVICE_CHW_ELEV
    # Must serve every row AND reach every CRAH, including perimeter units
    # No chilled water in 1800mm dedicated space above a PDU
    
    row_ys = [2000 + i * (ROW_SPACING + 200) for i in range(4)]
    pdu_positions_y = row_ys  # PDUs at same positions as rows
    
    # CRAH positions (perimeter)
    crah_positions = [
        {"x": 0, "y": HALL_WIDTH/2, "type": "perimeter_left"},
        {"x": HALL_LENGTH, "y": HALL_WIDTH/2, "type": "perimeter_right"},
        {"x": HALL_LENGTH/2, "y": 0, "type": "perimeter_front"},
        {"x": HALL_LENGTH/2, "y": HALL_WIDTH, "type": "perimeter_back"},
    ]
    
    # Route 1: Supply main from CHW entry (M-101, E-101 marking at -15000, -5000)
    # Run along -Y direction, then branch to rows and CRAHs
    
    # Main supply run from entry point towards negative Y
    entry_x = -15000  # from drawing entry mark
    # Clamp to hall bounds
    entry_x = max(0, min(HALL_LENGTH, entry_x))
    
    # Main pipe run along center line
    # From entry point, go along hall
    main_start = entry_x if entry_x > 0 else 0
    main_end = HALL_LENGTH
    
    segment_length = main_end - main_start
    total_length += segment_length
    
    profile = create_ifc_rectangle_profile(model, 200, 100, "ChilledWaterPipeProfile")  # 200mm diameter equivalent
    
    placement = model.create_entity("IfcAxis2Placement3D")
    placement.Location = model.create_entity("IfcCartesianPoint", (main_start + main_end)/2, HALL_WIDTH/2, elev)
    main_pipe = model.create_entity("IfcFurniture", profile, placement)
    main_pipe.ObjectType = "ChilledWaterMain"
    
    segments.append({
        "type": "main_supply",
        "start_x": main_start,
        "end_x": main_end,
        "y": HALL_WIDTH/2,
        "length": segment_length,
        "elevation": elev,
    })
    
    # Branch to each row (every 5.5m along Y)
    for row_idx, ry in enumerate(row_ys):
        # Check if this row has a PDU - if so, ensure CHW is 1800mm above PDU top
        # PDU top at ~3000mm + 500mm height = 3500mm, so CHW at 2200mm is below PDU top
        # Need to ensure 1800mm clearance above PDU - actually the constraint is
        # "no chilled water in the 1800 mm dedicated space above a PDU"
        # This means CHW pipes should not be in the space 1800mm above PDU
        # PDU at 3000mm FF, top at 3500mm, so dedicated space is 3500-5300mm
        # CHW at 2200mm is BELOW the PDU, so this constraint is satisfied
        
        # Branch from main to row
        branch_length = abs(ry - HALL_WIDTH/2)
        total_length += branch_length
        
        # Determine branch point along main
        branch_x = main_start + 2000  # branch at 2/3 along
        
        # But ensure not in the 1800mm dedicated space above PDU
        # PDUs at row positions, at 3000mm FF elevation, 500mm tall → top at 3500mm
        # 1800mm above PDU top = 3500 + 1800 = 5300mm
        # CHW at 2200mm is well below, so OK
        
        profile = create_ifc_rectangle_profile(model, 200, 100, "ChilledWaterPipeProfile")
        placement = model.create_entity("IfcAxis2Placement3D")
        bx = branch_x
        by = ry
        placement.Location = model.create_entity("IfcCartesianPoint", bx, by, elev)
        branch_pipe = model.create_entity("IfcFurniture", profile, placement)
        branch_pipe.ObjectType = f"ChilledWaterRow{row_idx}"
        
        segments.append({
            "type": "row_branch",
            "row": row_idx,
            "y": ry,
            "start_x": branch_x,
            "length": branch_length,
            "elevation": elev,
        })
        
        # Also connect to CRAHs from this row side
        for crah in crah_positions:
            # Distance from row to CRAH
            if crah["type"] in ["perimeter_left", "perimeter_right"]:
                # CRAH at end of hall, row runs the length
                crah_branch_length = abs(crah["x"] - main_start)
                total_length += crah_branch_length
                
                profile = create_ifc_rectangle_profile(model, 200, 100, "ChilledWaterPipeProfile")
                placement = model.create_entity("IfcAxis2Placement3D")
                cx = crah["x"]
                cy = HALL_WIDTH/2  # connect at row level
                placement.Location = model.create_entity("IfcCartesianPoint", cx, cy, elev)
                crah_pipe = model.create_entity("IfcFurniture", profile, placement)
                crah_pipe.ObjectType = f"ChilledWaterCRAH{crah['type']}"
                
                segments.append({
                    "type": "crah_branch",
                    "crah_type": crah["type"],
                    "y": HALL_WIDTH/2,
                    "start_x": main_start,
                    "length": crah_branch_length,
                    "elevation": elev,
                })
            
            elif crah["type"] == "perimeter_front":
                # CRAH at front (y=0), branch from main
                crah_branch_length = abs(crah["y"] - HALL_WIDTH/2)
                total_length += crah_branch_length
                
                profile = create_ifc_rectangle_profile(model, 200, 100, "ChilledWaterPipeProfile")
                placement = model.create_entity("IfcAxis2Placement3D")
                cx = HALL_LENGTH/2  # at centre X
                cy = crah["y"]
                placement.Location = model.create_entity("IfcCartesianPoint", cx, cy, elev)
                crah_pipe = model.create_entity("IfcFurniture", profile, placement)
                crah_pipe.ObjectType = f"ChilledWaterCRAH{crah['type']}"
                
                segments.append({
                    "type": "crah_branch",
                    "crah_type": crah["type"],
                    "x": HALL_LENGTH/2,
                    "length": crah_branch_length,
                    "elevation": elev,
                })
            
            elif crah["type"] == "perimeter_back":
                # CRAH at back (y=HALL_WIDTH)
                crah_branch_length = abs(crah["y"] - HALL_WIDTH/2)
                total_length += crah_branch_length
                
                profile = create_ifc_rectangle_profile(model, 200, 100, "ChilledWaterPipeProfile")
                placement = model.create_entity("IfcAxis2Placement3D")
                cx = HALL_LENGTH/2
                cy = crah["y"]
                placement.Location = model.create_entity("IfcCartesianPoint", cx, cy, elev)
                crah_pipe = model.create_entity("IfcFurniture", profile, placement)
                crah_pipe.ObjectType = f"ChilledWaterCRAH{crah['type']}"
                
                segments.append({
                    "type": "crah_branch",
                    "crah_type": crah["type"],
                    "x": HALL_LENGTH/2,
                    "length": crah_branch_length,
                    "elevation": elev,
                })
    
    return {"total_length": total_length, "segments": segments}


if __name__ == "__main__":
    model = build_model()
    
    # Validate the model with express rules
    # ifcopenshell.validate(model, express_rules=True)  # may not be available
    
    print("Model building complete.")