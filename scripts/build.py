"""Build an offline web view and, when requested, a native editable SKP."""
import argparse
from collections import Counter
import json
from math import sqrt
from pathlib import Path
import shutil
import sys
import tempfile

from model import Building, positive
from sketchup import Native, PALETTE, find_api


def triangles(mesh):
    for face in mesh.faces:
        for i in range(1,len(face)-1):
            a,b,c=face[0],face[i],face[i+1]
            u=[q-p for p,q in zip(a,b)]
            v=[q-p for p,q in zip(a,c)]
            n=[u[1]*v[2]-u[2]*v[1],u[2]*v[0]-u[0]*v[2],u[0]*v[1]-u[1]*v[0]]
            length=sqrt(sum(x*x for x in n))
            if length<1e-6:
                continue
            norm=[round(x/length,5) for x in n]
            yield a,b,c,norm


def viewer(building,name):
    parts=[]
    bounds=[[float("inf")]*3,[float("-inf")]*3]
    for mesh in sorted(building.meshes,key=lambda p:p.category=="glass"):
        vertices=[]
        for a,b,c,n in triangles(mesh):
            for point in (a,b,c):
                for i,x in enumerate(point):
                    bounds[0][i]=min(bounds[0][i],x)
                    bounds[1][i]=max(bounds[1][i],x)
                vertices.extend([*(round(x/1000,6) for x in point),*n])
        if vertices:
            parts.append({"category":mesh.category,"level":mesh.level,"color":PALETTE[mesh.category],"vertices":vertices})
    if not parts:
        raise ValueError("No drawable geometry.")
    data={"name":name,"parts":parts,"size":[(b-a)/1000 for a,b in zip(*bounds)],
          "center":[(a+b)/2000 for a,b in zip(*bounds)],"levels":building.levels,
          "door_views":building.door_views}
    template=(Path(__file__).parent.parent/"assets"/"viewer.html").read_text(encoding="utf-8")
    return template.replace("__MODEL_DATA__",json.dumps(data,ensure_ascii=False,separators=(",",":")).replace("<","\\u003c")),data


def main():
    if sys.argv[1:2]==["inspect-dxf"]:
        from extract_dxf import inspect
        inspect(sys.argv[2:])
        return
    if sys.argv[1:2]==["extract-dxf"]:
        from extract_dxf import main as extract
        extract(sys.argv[2:])
        return

    parser=argparse.ArgumentParser()
    parser.add_argument("source",type=Path)
    parser.add_argument("output",type=Path)
    parser.add_argument("--web-only",action="store_true")
    parser.add_argument("--merge-planar",action="store_true",help="Merge and audit native wall and floor surfaces.")
    args=parser.parse_args()
    doc=json.loads(args.source.read_text(encoding="utf-8-sig"))
    out=args.output.resolve()
    filenames=["网页模型.html","模型检查.json"]+([] if args.web_only else ["建筑模型.skp"])
    if any((out/n).exists() for n in filenames):
        parser.error("Use a new output folder or remove older outputs yourself.")
    building=Building(doc)
    html,data=viewer(building,str(doc.get("name","建筑模型")))
    plan_check=doc.get("plan_check")
    if plan_check is not None:
        expected=plan_check["size_mm"]
        if len(expected)!=2:
            parser.error("plan_check.size_mm must contain the CAD width and depth.")
        tolerance=positive(plan_check.get("tolerance_mm",50),"plan_check.tolerance_mm")
        envelope=[point for mesh in building.meshes if mesh.category in {"wall","floor","column","parapet"}
                  for face in mesh.faces for point in face]
        measured=[round(max(p[i] for p in envelope)-min(p[i] for p in envelope),2) for i in range(2)]
        if any(abs(a-positive(b,"plan_check.size_mm"))>tolerance for a,b in zip(measured,expected)):
            parser.error(f"Model plan size {measured} mm differs from CAD {expected} mm "
                         f"(tolerance {tolerance} mm). Check origin, units and layer bounds.")
    out.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".floorplan-model-",dir=out) as temp:
        staging=Path(temp)
        (staging/filenames[0]).write_text(html,encoding="utf-8")
        report={"web_size_mm":[round(x*1000,2) for x in data["size"]],
                "openings":building.accepted,"levels":building.levels,"groups_by_category":dict(Counter(m.category for m in building.meshes)),
                "assumptions":building.assumptions,"warnings":building.warnings,
                "door_view_count":len(building.door_views)}
        if plan_check is not None:
            report["plan_check"]={"expected_size_mm":expected,"measured_size_mm":measured,"tolerance_mm":tolerance,"passed":True}
        if not args.web_only:
            api=find_api()
            with Native(api,merge_planar=args.merge_planar) as runtime:
                skp=runtime.export(building,staging/"建筑模型.skp")
            if any(abs(a-b)>1 for a,b in zip(skp["size_mm"],report["web_size_mm"])):
                raise RuntimeError("Web and SKP extents do not match.")
            report["skp"]=skp
        (staging/"模型检查.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
        for filename in filenames:
            with (out/filename).open("xb") as dest, (staging/filename).open("rb") as src:
                shutil.copyfileobj(src,dest)
    print(json.dumps({"output":str(out),"groups":sum(report["groups_by_category"].values()),"warnings":len(building.warnings),
                      "skp":not args.web_only},ensure_ascii=True))


if __name__=="__main__":
    main()
