"""Extract selectable closed wall and slab loops from a 2D DXF."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path

import ezdxf
from ezdxf import bbox
from ezdxf.path import make_path
from shapely import union_all
from shapely.geometry import Polygon

from model import polygons, positive

UNITS_TO_MM={1:25.4,2:304.8,4:1,5:10,6:1000}


def inspect(argv=None):
    """Report source entities before choosing which geometry to build."""
    parser=argparse.ArgumentParser(prog="inspect-dxf")
    parser.add_argument("source",type=Path)
    parser.add_argument("output",type=Path)
    args=parser.parse_args(argv)
    doc=ezdxf.readfile(args.source)
    factor=UNITS_TO_MM.get(doc.units)
    entities=list(doc.modelspace())
    layers=defaultdict(list)
    for entity in entities:
        layers[entity.dxf.layer].append(entity)
    inventory={}
    for name,items in sorted(layers.items()):
        bounds=bbox.extents(items)
        inventory[name]={
            "entities":dict(Counter(e.dxftype() for e in items)),
            "closed_polylines":sum(e.dxftype() in {"LWPOLYLINE","POLYLINE"} and e.is_closed for e in items),
            "blocks":dict(Counter(e.dxf.name for e in items if e.dxftype()=="INSERT")),
            "bounds_dxf":[list(bounds.extmin),list(bounds.extmax)] if bounds.has_data else None,
        }
    dimensions=[]
    for entity in doc.modelspace().query("DIMENSION"):
        if (entity.dxf.dimtype & 7) not in (0,1):
            continue
        value=entity.get_measurement()
        if isinstance(value,(int,float)):
            dimensions.append({"handle":entity.dxf.handle,"type":"linear",
                               "measurement_dxf":round(value,4),
                               "measurement_mm":round(value*factor,4) if factor else None,
                               "text":entity.dxf.get("text","")})
    data={"insunits":doc.units,"unit_mm":factor,
          "layouts":{layout.name:len(layout) for layout in doc.layouts},
          "model_layers":inventory,"linear_dimensions":dimensions}
    with args.output.open("x",encoding="utf-8") as file:
        json.dump(data,file,ensure_ascii=False,indent=2)
    print(json.dumps({"layers":len(inventory),"linear_dimensions":len(dimensions),"unit_mm":factor}))


def regions(entities,names,factor):
    selected=[]
    seen=set()
    skipped=0
    for e in entities:
        if e.dxf.layer.casefold() not in names:
            continue
        if e.dxftype() not in {"LWPOLYLINE","POLYLINE"} or not e.is_closed:
            skipped+=1
            continue
        path=make_path(e)
        vertices=list(path.flattening(1/factor))
        if any(abs(v.z-vertices[0].z)*factor>.5 for v in vertices):
            raise ValueError(f"Nonplanar boundary on {e.dxf.layer}.")
        contour=Polygon([(v.x*factor,-v.y*factor) for v in vertices])
        if not contour.is_valid or contour.area<1:
            raise ValueError(f"Invalid closed outline on {e.dxf.layer}. Clean it in CAD.")
        key=contour.normalize().wkb
        if key not in seen:
            selected.append(contour)
            seen.add(key)

    ordered=sorted(selected,key=lambda p:p.area,reverse=True)
    parents=[]
    for i,shape in enumerate(ordered):
        enclosing=[j for j,p in enumerate(ordered[:i]) if p.contains(shape) and p.boundary.disjoint(shape.boundary)]
        parents.append(enclosing[-1] if enclosing else None)
    depth=[]
    holes={}
    for i,parent in enumerate(parents):
        depth.append(0 if parent is None else depth[parent]+1)
        if depth[i]%2:
            holes.setdefault(parent,[]).append(ordered[i].exterior.coords)
    merged=union_all([Polygon(p.exterior.coords,holes.get(i,[])) for i,p in enumerate(ordered) if depth[i]%2==0])
    def loop(ring):
        return [list(v) for v in list(ring.coords)[:-1]]
    return [{"outer":loop(p.exterior),"holes":[loop(r) for r in p.interiors]} for p in polygons(merged)],skipped


def main(argv=None):
    parser=argparse.ArgumentParser()
    parser.add_argument("source",type=Path)
    parser.add_argument("output",type=Path)
    parser.add_argument("--wall-layer",action="append",required=True)
    parser.add_argument("--floor-layer",action="append",default=[])
    parser.add_argument("--unit-mm",type=float)
    args=parser.parse_args(argv)
    if args.output.exists() or args.output.suffix.lower()!=".json":
        parser.error("Provide a new JSON output path.")
    doc=ezdxf.readfile(args.source)
    factor=positive(args.unit_mm,"unit-mm") if args.unit_mm is not None else UNITS_TO_MM.get(doc.units)
    if factor is None:
        parser.error("Confirm the drawing scale and pass --unit-mm (millimetres per drawing unit).")
    entities=list(doc.modelspace())
    walls,skip1=regions(entities,{n.casefold() for n in args.wall_layer},factor)
    if not walls:
        parser.error("No closed wall loops in the selected layers.")
    slabs,skip2=regions(entities,{n.casefold() for n in args.floor_layer},factor)
    data={"name":args.source.stem,"units":"mm","wall_regions":walls,"floor_regions":slabs,
          "doors":[],"windows":[],"items":[],
          "notes":["此提取只读取指定图层的二维闭合边界。门窗、室内构件和层高由实际图纸补录。"]}
    with args.output.open("x",encoding="utf-8") as file:
        json.dump(data,file,ensure_ascii=False,indent=2)
    print(json.dumps({"walls":len(walls),"floor_regions":len(slabs),"skipped_other_entities":skip1+skip2}))


if __name__=="__main__":
    main()
