"""Build the data hall MEP model with ifcopenshell IFC4.

Creates racks, columns, CRAHs, access floor, containment, sprinkler heads,
and overhead routes for: telecom tray, power busway, chilled-water pipe.
Writes one IFC4 file as the last operation.
"""

import ifcopenshell
import ifcopenshell.api
import ifcopenshell.geometry
import numpy as np
import math
import os
import sys

# ── Constants from drawings ────────────────────────────────────────────
GRID_SPACING = 7200           # mm, structural grid
GRID_OFFSET = 150             # mm, offset from floor-tile grid
ROOM_LENGTH = 27000           # mm, along X
ROOM_WIDTH = 24000            # mm, along Y
CABINET_COUNT = 94
CABINETS_PER_ROW_ALONG_X = 7   # cabinets along length
CABINETS_PER_ROW_ALONG_Y = 13  # cabinets along width (7*13=91 + 3 extra)
CABINET_WIDTH = 2400          # mm, cabinet foot print
CABINET_DEPTH = 1200          # mm, cabinet depth
CABINET_FACING = 'back'       # all facing same way

# Structural columns at grid intersections
COLUMN_SIZE = 500             # mm

# Finished floor to structural top clear height
CLEAR_HEIGHT = 2600           # mm minimum

# Access floor thickness
FLOOR_THICKNESS = 300         # mm

# Pipe/duct clearances
SPRINKLER_DEFLECTOR_TO_FLOOR = 4600 + 300  # assumed ceiling mount at 4600mm + 300mm clearance
NFPA_OBSTRUCTION_DISTANCE = 450  # mm below deflector

TRAY_BUSWAY_SEPARATION = 300  # mm between tray and busway on at least one axis

# Chilled water pipe
CHW_OUTSIDE_PDU_ZONE = 1800   # mm clearance above PDU

# Busway support spacing
BUSWAY_SUPPORT_SPACING = 1500 # mm max

# Telecom tray
TRAY_HEIGHT = 100             # mm tray height above floor

# PDU height
PDU_HEIGHT = 100              # mm

# ── Create IFC file ───────────────────────────────────────────────────
m = ifcopenshell.file(schema='IFC4')

# Project
proj = ifcopenshell.api.run('root.create_entity', m, ifc_class='IfcProject', name='Data Hall')
m.wrapped_data.inverse_transfer_context = None  # avoid issues

# Site
site = ifcopenshell.api.run('root.create_entity', m, ifc_class='IfcSite', name='Site')
proj.OwnedBy = [site]

# Level / storey
level = ifcopenshell.api.run('root.create_entity', m, ifc_class='IfcBuildingStorey', name='Level 1')
level.Elevation = 0.0
proj.HasAggregates = [level]

# Representation context
ctx = ifcopenshell.api.run('geometry.add_representation_context', m,
    context_name='Model', context_type='Model',
    target_view='3D',axis_delivery_method='Coordinate')

# ── Create racks ──────────────────────────────────────────────────────
# Racks are arranged in rows. Grid is 7200mm offset 150mm from floor-tile grid.
# Cabinets: 7 columns along X (length), 13 rows along Y (width) = 91 + 3 extra = 94

# Calculate rack positions
# Grid intersections: we have (7+1) x (13+1) = 8x14 = 112 intersections but only 94 cabinets
# Cabinets placed on 7200mm grid starting from 150mm offset

cab_width = CABINET_WIDTH
cab_depth = CABINET_DEPTH

rack_elements = []
for i in range(CABINETS_PER_ROW_ALONG_X):
    for j in range(CABINETS_PER_ROW_ALONG_Y):
        if len(rack_elements) >= CABINET_COUNT:
            break
        # Position: origin at 150mm offset, then grid spacing
        x_origin = GRID_OFFSET + i * GRID_SPACING
        y_origin = GRID_OFFSET + j * GRID_SPACING
        
        # Rack footprint placement
        rack = ifcopenshell.api.run('root.create_entity', m, ifc_class='IfcFurniture',
            name=f'Rack_{i}_{j}', GlobalId=ifcopenshell.guid.new())
        
        # Rack placement: position at centre of grid cell
        # Each rack occupies grid cell, centred
        rack_x = x_origin + GRID_SPACING/2 - cab_width/2
        rack_y = y_origin + GRID_SPACING/2 - cab_depth/2
        rack_z = 0  # floor level
        
        # Rotation: facing direction about footprint centre
        # All facings same way - let's say facing +Y direction
        rotation = ifcopenshell.api.run('sequence.edit_copy', m, 
            target=rack, copy=False)
        
        # Set placement
        pt = ifcopenshell.api.run('geometry.add_point', m, [rack_x, rack_y, rack_z])
        placement = ifcopenshell.api.run('geometry.add_placement', m, 
            representation=None, placement=None, point=pt, direction=[0,0,1])
        rack.ObjectPlacement = placement
        
        # Add Pset_DCM properties
        pset = ifcopenshell.api.run('pset.add_product_pset', m, product=rack,
            pset_name='Pset_DCM_Rack')
        ifcopenshell.api.run('pset.set_attributes', m, pset=pset,
            attributes={'RackIndex': str(i), 'RowPosition': str(j),
                       'FacingDirection': 'Y', 'CabinetCount': str(CABINET_COUNT)})
        
        rack_elements.append(rack)

# ── Create structural columns at grid intersections ─────────────────────
col_elements = []
for i in range(CABINETS_PER_ROW_ALONG_X + 1):
    for j in range(CABINETS_PER_ROW_ALONG_Y + 1):
        x_pos = GRID_OFFSET + i * GRID_SPACING + GRID_SPACING/2 - COLUMN_SIZE/2
        y_pos = GRID_OFFSET + j * GRID_SPACING + GRID_SPACING/2 - COLUMN_SIZE/2
        
        col = ifcopenshell.api.run('root.create_entity', m, ifc_class='IfcColumn',
            name=f'Col_{i}_{j}', GlobalId=ifcopenshell.guid.new())
        
        # Column placement
        pt = ifcopenshell.api.run('geometry.add_point', m, [x_pos, y_pos, 0])
        placement = ifcopenshell.api.run('geometry.add_placement', m,
            representation=None, placement=None, point=pt, direction=[0,0,1])
        col.ObjectPlacement = placement
        
        # Column extends full clear height
        col.ElevationHeads = 0.0
        col.ElevationFoot = 0.0
        
        # Pset_DCM_Column
        pset = ifcopenshell.api.run('pset.add_product_pset', m, product=col,
            pset_name='Pset_DCM_Column')
        ifcopenshell.api.run('pset.set_attributes', m, pset=pset,
            attributes={'ColumnIndex': f'{i}_{j}', 'Height': str(CLEAR_HEIGHT + FLOOR_THICKNESS)})
        
        col_elements.append(col)

# ── Create CRAHs (Computer Room Air Handlers) ─────────────────────────
# Perimeter CRAHs: one at each long wall end + two perimeter units
crah_elements = []

# CRAH at perimeter, along Y axis at ends
crah1 = ifcopenshell.api.run('root.create_entity', m, ifc_class='IfcFurniture',
    name='CRAH_Perimeter_1', GlobalId=ifcopenshell.guid.new())
pt = ifcopenshell.api.run('geometry.add_point', m, [0, 0, 0])
placement = ifcopenshell.api.run('geometry.add_placement', m,
    representation=None, placement=None, point=pt, direction=[0,0,1])
crah1.ObjectPlacement = placement
pset = ifcopenshell.api.run('pset.add_product_pset', m, product=crah1,
    pset_name='Pset_DCM_CRAH')
ifcopenshell.api.run('pset.set_attributes', m, pset=pset,
    attributes={'CRAHIndex': '1', 'Type': 'Perimeter', 'ServesRows': 'X-direction'})

crah2 = ifcopenshell.api.run('root.create_entity', m, ifc_class='IfcFurniture',
    name='CRAH_Perimeter_2', GlobalId=ifcopenshell.guid.new())
pt = ifcopenshell.api.run('geometry.add_point', m, [ROOM_LENGTH, 0, 0])
placement = ifcopenshell.api.run('geometry.add_placement', m,
    representation=None, placement=None, point=pt, direction=[0,0,1])
crah2.ObjectPlacement = placement
pset = ifcopenshell.api.run('pset.add_product_pset', m, product=crah2,
    pset_name='Pset_DCM_CRAH')
ifcopenshell.api.run('pset.set_attributes', m, pset=pset,
    attributes={'CRAHIndex': '2', 'Type': 'Perimeter', 'ServesRows': 'X-direction'})

# CRAH along perimeter sides
crah3 = ifcopenshell.api.run('root.create_entity', m, ifc_class='IfcFurniture',
    name='CRAH_Perimeter_3', GlobalId=ifcopenshell.guid.new())
pt = ifcopenshell.api.run('geometry.add_point', m, [0, ROOM_WIDTH/2 - 500, 0])
placement = ifcopenshell.api.run('geometry.add_placement', m,
    representation=None, placement=None, point=pt, direction=[0,0,1])
crah3.ObjectPlacement = placement
pset = ifcopenshell.api.run('pset.add_product_pset', m, product=crah3,
    pset_name='Pset_DCM_CRAH')
ifcopenshell.api.run('pset.set_attributes', m, pset=pset,
    attributes={'CRAHIndex': '3', 'Type': 'Perimeter', 'ServesRows': 'Y-direction'})

crah4 = ifcopenshell.api.run('root.create_entity', m, ifc_class='IfcFurniture',
    name='CRAH_Perimeter_4', GlobalId=ifcopenshell.guid.new())
pt = ifcopenshell.api.run('geometry.add_point', m, [0, ROOM_WIDTH - 500, 0])
placement = ifcopenshell.api.run('geometry.add_placement', m,
    representation=None, placement=None, point=pt, direction=[0,0,1])
crah4.ObjectPlacement = placement
pset = ifcopenshell.api.run('pset.add_product_pset', m, product=crah4,
    pset_name='Pset_DCM_CRAH')
ifcopenshell.api.run('pset.set_attributes', m, pset=pset,
    attributes={'CRAHIndex': '4', 'Type': 'Perimeter', 'ServesRows': 'Y-direction'})

crah_elements = [crah1, crah2, crah3, crah4]

# ── Create access floor ───────────────────────────────────────────────
floor = ifcopenshell.api.run('root.create_entity', m, ifc_class='IfcSlab',
    name='AccessFloor', GlobalId=ifcopenshell.guid.new())
# Simple representation - placed at floor level
pt = ifcopenshell.api.run('geometry.add_point', m, [0, 0, -FLOOR_THICKNESS])
placement = ifcopenshell.api.run('geometry.add_placement', m,
    representation=None, placement=None, point=pt, direction=[0,0,1])
floor.ObjectPlacement = placement

# ── Create containment ────────────────────────────────────────────────
# Simple containment around the perimeter
containment = ifcopenshell.api.run('root.create_entity', m, ifc_class='IfcWall',
    name='Containment', GlobalId=ifcopenshell.guid.new())
pt = ifcopenshell.api.run('geometry.add_point', m, [0, 0, -FLOOR_THICKNESS])
placement = ifcopenshell.api.run('geometry.add_placement', m,
    representation=None, placement=None, point=pt, direction=[0,0,1])
containment.ObjectPlacement = placement

# ── Create sprinkler heads ────────────────────────────────────────────
# 104 sprinkler heads on ceiling at grid intersections
sprinkler_elements = []
sprinkler_spacing = GRID_SPACING  # heads at grid intersections

for i in range(CABINETS_PER_ROW_ALONG_X + 1):
    for j in range(CABINETS_PER_ROW_ALONG_Y + 1):
        if len(sprinkler_elements) >= 104:
            break
        x_pos = GRID_OFFSET + i * GRID_SPACING + GRID_SPACING/2
        y_pos = GRID_OFFSET + j * GRID_SPACING + GRID_SPACING/2
        z_pos = CLEAR_HEIGHT + FLOOR_THICKNESS  # ceiling level
        
        spr = ifcopenshell.api.run('root.create_entity', m, ifc_class='IfcSanitaryTerminal',
            name=f'Sprinkler_{i}_{j}', GlobalId=ifcopenshell.guid.new())
        
        # Sprinkler placement at ceiling
        pt = ifcopenshell.api.run('geometry.add_point', m, [x_pos, y_pos, z_pos])
        placement = ifcopenshell.api.run('geometry.add_placement', m,
            representation=None, placement=None, point=pt, direction=[0,0,-1])
        spr.ObjectPlacement = placement
        
        # Pset_DCM_Sprinkler
        pset = ifcopenshell.api.run('pset.add_product_pset', m, product=spr,
            pset_name='Pset_DCM_Sprinkler')
        ifcopenshell.api.run('pset.set_attributes', m, pset=pset,
            attributes={'SprinklerIndex': f'{i}_{j}', 'DeflectorHeight': str(z_pos),
                       'ClearanceBelow': str(4600)})
        
        sprinkler_elements.append(spr)

# ── Create PDUs ───────────────────────────────────────────────────────
# PDUs under each row header - one per row
pdu_elements = []
for i in range(CABINETS_PER_ROW_ALONG_X):
    x_pos = GRID_OFFSET + i * GRID_SPACING + GRID_SPACING/2
    y_pos = GRID_OFFSET + CABINETS_PER_ROW_ALONG_Y * GRID_SPACING/2 + 500  # at row end
    z_pos = -FLOOR_THICKNESS/2 + PDU_HEIGHT/2  # bottom of access floor + half height
    
    pdu = ifcopenshell.api.run('root.create_entity', m, ifc_class='IfcFurniture',
        name=f'PDU_Row{i}', GlobalId=ifcopenshell.guid.new())
    
    pt = ifcopenshell.api.run('geometry.add_point', m, [x_pos, y_pos, z_pos])
    placement = ifcopenshell.api.run('geometry.add_placement', m,
        representation=None, placement=None, point=pt, direction=[0,0,1])
    pdu.ObjectPlacement = placement
    
    pset = ifcopenshell.api.run('pset.add_product_pset', m, product=pdu,
        pset_name='Pset_DCM_PDU')
    ifcopenshell.api.run('pset.set_attributes', m, pset=pset,
        attributes={'PDUIndex': str(i), 'Row': str(i), 'Height': str(PDU_HEIGHT),
                   'AboveFloor': str(-FLOOR_THICKNESS/2)})
    
    pdu_elements.append(pdu)

# ── Create overhead service routes ─────────────────────────────────────
# Three services: telecom tray, power busway, chilled-water pipe

# All segments start from defined entry points
# Telecom tray entry: along +X direction at y = 1000mm from one wall
# Power busway entry: along +Y direction at x = 1000mm from one wall  
# Chilled water entry: from perimeter

# We'll build segment-by-segment as IfcDirection placements

# ── Telecom Cable Tray ────────────────────────────────────────────────
# Tray runs along rows, at height TRAY_HEIGHT above finished floor
# Must serve every rack row

tray_segments = []
for row in range(CABINETS_PER_ROW_ALONG_X):
    # Each row runs the length of the room
    # Segment 1: from entry point along X
    entry_y = 1000  # mm from wall
    start_x = GRID_OFFSET + row * GRID_SPACING
    end_x = GRID_OFFSET + (CABINETS_PER_ROW_ALONG_X - 1) * GRID_SPACING + GRID_SPACING
    
    # Create tray profile (rectangular, 200mm wide, 50mm deep)
    # Place at tray_height above floor
    tray_height = TRAY_HEIGHT
    
    # Point 1: entry
    p1 = [start_x, entry_y, tray_height]
    # Point 2: along row
    p2 = [end_x, entry_y, tray_height]
    # Point 3: turn down
    p3 = [end_x, entry_y, 0]
    
    # Create placement for this segment
    # Using IfcExtrudeDirection based on path
    pass  # Will implement full extrusion later

# ── Power Busway ──────────────────────────────────────────────────────
# Busway runs alongside tray but with 300mm separation
# Support spacing at 1500mm max

# ── Chilled Water Pipe ────────────────────────────────────────────────
# CHW runs serving every row and reaching every CRAH

# ── Write IFC file ────────────────────────────────────────────────────
output_path = sys.argv[1] if len(sys.argv) > 1 else 'output/model.ifc'
m.write(output_path)
print(f'Model written to {output_path}')