"""Write and reopen a native SKP using a locally installed Windows SketchUp API."""
from collections import defaultdict
import ctypes as c
from math import sqrt
import os
from pathlib import Path

from shapely import union_all
from shapely.geometry import Polygon
from shapely.geometry.polygon import orient

from model import polygons

PALETTE={"wall":(.92,.93,.90,1),"floor":(.91,.85,.74,1),
         "glass":(.55,.82,.86,.43),"frame":(.42,.59,.60,1),"wood":(.77,.64,.49,1),"cabinet":(.76,.66,.55,1),"table":(.62,.77,.73,1),
         "soft":(.65,.79,.73,1),"soft_trim":(.49,.67,.61,1),"linen":(.98,.96,.91,1),"plant":(.46,.66,.43,1),"parapet":(.79,.84,.81,1),
         "fixture":(.94,.95,.93,1),"door":(.63,.37,.23,1),
         "column":(.79,.83,.81,1),"partition":(.81,.87,.84,1),
         "exhibit":(.77,.86,.82,1),"stair":(.76,.81,.83,1)}

class Point(c.Structure):
    _fields_=[(name,c.c_double) for name in ("x","y","z")]

class Bounds(c.Structure):
    _fields_=[("minimum",Point),("maximum",Point)]

class Color(c.Structure):
    _fields_=[(name,c.c_uint8) for name in ("r","g","b","a")]

Ref=c.c_void_p
PRef=c.POINTER(Ref)
Size=c.c_size_t
PSize=c.POINTER(Size)
PPoint=c.POINTER(Point)
byref=c.byref


def find_api():
    explicit=os.environ.get("WORKBUDDY_SKETCHUP_API")
    if explicit:
        p=Path(explicit)
        if p.is_file() and p.name.lower()=="sketchupapi.dll":
            return p
        raise ValueError("WORKBUDDY_SKETCHUP_API must point to an existing SketchUpAPI.dll.")
    if os.name!="nt":
        raise RuntimeError("Native SKP export requires the Windows SketchUp API.")
    import winreg
    results=[]
    key=r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,key) as root:
        for i in range(winreg.QueryInfoKey(root)[0]):
            with winreg.OpenKey(root,winreg.EnumKey(root,i)) as entry:
                try:
                    name=winreg.QueryValueEx(entry,"DisplayName")[0]
                    folder=Path(winreg.QueryValueEx(entry,"InstallLocation")[0])
                except FileNotFoundError:
                    continue
            if name.startswith("SketchUp ") and name[9:].isdigit():
                for path in (folder/"SketchUpAPI.dll",folder/"SketchUp"/"SketchUpAPI.dll"):
                    if path.is_file():
                        results.append((int(name[9:]),path))
    if not results:
        raise RuntimeError("SketchUp API not found. Set WORKBUDDY_SKETCHUP_API.")
    return max(results)[1]


def encode(path):
    return os.fspath(path).encode("utf-8")


def planar_surfaces(faces):
    """Join axis-aligned coplanar faces with equal winding; retain oblique faces."""
    planes=defaultdict(list)
    surfaces=[]
    for face in faces:
        axis=next((i for i in range(3)
                   if max(p[i] for p in face)-min(p[i] for p in face)<.0005),None)
        if axis is None:
            surfaces.append((face,))
            continue
        u,v=(axis+1)%3,(axis+2)%3
        polygon=Polygon([(round(p[u],3),round(p[v],3)) for p in face])
        if not polygon.is_valid or polygon.area<=.005:
            surfaces.append((face,))
            continue
        planes[axis,round(face[0][axis],3),polygon.exterior.is_ccw].append(polygon)
    for (axis,offset,ccw),faces_on_plane in planes.items():
        def ring(coords):
            return tuple(tuple((offset,u,v)[(i-axis)%3] for i in range(3))
                         for u,v in list(coords)[:-1])
        for polygon in polygons(union_all(faces_on_plane,grid_size=.001)):
            polygon=orient(polygon,sign=1 if ccw else -1)
            surfaces.append(tuple(ring(r.coords) for r in (polygon.exterior,*polygon.interiors)))
    return surfaces


def packed(surfaces):
    vertices={}
    faces=[]
    for face in surfaces:
        rings=[]
        for ring in face:
            indices=[]
            for vertex in ring:
                snapped=tuple(round(x,3) for x in vertex)
                indices.append(vertices.setdefault(snapped,len(vertices)))
            if len(set(indices))!=len(indices):
                break
            rings.append(indices)
        else:
            faces.append(rings)
    return (Point*len(vertices))(*(Point(*(v/25.4 for v in p)) for p in vertices)),faces


def face_area(face):
    edges=list(zip(face,face[1:]+face[:1]))
    normal=[sum(a[(i+1)%3]*b[(i+2)%3]-a[(i+2)%3]*b[(i+1)%3] for a,b in edges)
            for i in range(3)]
    return sqrt(sum(v*v for v in normal))/2


class Native:
    def __init__(self,path,merge_planar=False):
        self.path=path
        self.merge_planar=merge_planar
        self.planar_checks={}

    def __enter__(self):
        self.directory=os.add_dll_directory(str(self.path.parent))
        try:
            self.lib=c.CDLL(str(self.path))
            self.lib.SUInitialize.restype=None
            self.lib.SUTerminate.restype=None
            self.lib.SUInitialize()
        except BaseException:
            self.directory.close()
            raise
        return self

    def __exit__(self,*args):
        self.lib.SUTerminate()
        self.directory.close()

    def call(self,name,signature,*args):
        fun=getattr(self.lib,name)
        fun.argtypes=signature
        fun.restype=c.c_int
        result=fun(*args)
        if result!=0:
            raise RuntimeError(f"SketchUp API {name} returned {result}.")

    def ref(self,name,*args):
        out=Ref()
        self.call(name,[type(a) for a in args]+[PRef],*args,byref(out))
        return out

    def named_group(self,parent,name):
        group=self.ref("SUGroupCreate")
        self.call("SUEntitiesAddGroup",[Ref,Ref],parent,group)
        self.call("SUGroupSetName",[Ref,c.c_char_p],group,name.encode("utf-8"))
        return self.ref("SUGroupGetEntities",group)

    def group(self,root,mesh,material):
        entities=self.named_group(root,mesh.name)
        geom=self.ref("SUGeometryInputCreate")
        try:
            merge=self.merge_planar and mesh.category in {"wall","floor"}
            surfaces=planar_surfaces(mesh.faces) if merge else [(face,) for face in mesh.faces]
            points,faces=packed(surfaces)
            self.call("SUGeometryInputSetVertices",[Ref,Size,PPoint],geom,len(points),points)
            for face in faces:
                index=Size()
                for ring_index,ring in enumerate(face):
                    loop=self.ref("SULoopInputCreate")
                    try:
                        for vertex in ring:
                            self.call("SULoopInputAddVertexIndex",[Ref,Size],loop,vertex)
                        if ring_index:
                            self.call("SUGeometryInputFaceAddInnerLoop",[Ref,Size,PRef],geom,index,byref(loop))
                        else:
                            self.call("SUGeometryInputAddFace",[Ref,PRef,PSize],geom,byref(loop),byref(index))
                    finally:
                        if loop:
                            self.call("SULoopInputRelease",[PRef],byref(loop))
            self.call("SUEntitiesFill",[Ref,Ref,c.c_bool],entities,geom,True)
        finally:
            self.call("SUGeometryInputRelease",[PRef],byref(geom))
        softened=self.soften_planar_seams(entities)
        count=Size()
        self.call("SUEntitiesGetNumFaces",[Ref,PSize],entities,byref(count))
        if not count.value:
            raise RuntimeError(f"SketchUp group is empty: {mesh.name}")
        handles=(Ref*count.value)()
        self.call("SUEntitiesGetFaces",[Ref,Size,PRef,PSize],entities,len(handles),handles,byref(count))
        if merge:
            area=c.c_double()
            actual=0
            for handle in handles[:count.value]:
                self.call("SUFaceGetArea",[Ref,c.POINTER(c.c_double)],handle,byref(area))
                actual+=area.value*25.4**2
            expected=sum(map(face_area,mesh.faces))
            if abs(actual-expected)>max(10000,expected*.00005):
                raise RuntimeError(f"Coplanar face area changed for {mesh.name}: "
                                   f"{expected/1e6:.3f} to {actual/1e6:.3f} m²")
            self.planar_checks[mesh.name]={"mesh_faces":len(mesh.faces),
                                          "skp_faces":count.value,
                                          "area_mm2":round(actual,2)}
        for handle in handles[:count.value]:
            self.call("SUFaceSetFrontMaterial",[Ref,Ref],handle,material)
            self.call("SUFaceSetBackMaterial",[Ref,Ref],handle,material)
        return softened

    def soften_planar_seams(self,entities):
        count=Size()
        self.call("SUEntitiesGetNumEdges",[Ref,c.c_bool,PSize],entities,False,byref(count))
        edges=(Ref*count.value)()
        self.call("SUEntitiesGetEdges",[Ref,c.c_bool,Size,PRef,PSize],entities,False,len(edges),edges,byref(count))
        faces=(Ref*2)()
        attached=Size()
        first,second=Point(),Point()
        softened=0
        for edge in edges[:count.value]:
            self.call("SUEdgeGetNumFaces",[Ref,PSize],edge,byref(attached))
            if attached.value!=2:
                continue
            self.call("SUEdgeGetFaces",[Ref,Size,PRef,PSize],edge,2,faces,byref(attached))
            self.call("SUFaceGetNormal",[Ref,PPoint],faces[0],byref(first))
            self.call("SUFaceGetNormal",[Ref,PPoint],faces[1],byref(second))
            dot=first.x*second.x+first.y*second.y+first.z*second.z
            if dot>1-1e-8:
                self.call("SUEdgeSetSoft",[Ref,c.c_bool],edge,True)
                softened+=1
        return softened

    def material(self,model,kind):
        ref=self.ref("SUMaterialCreate")
        self.call("SUMaterialSetName",[Ref,c.c_char_p],ref,kind.encode("ascii"))
        color=Color(*(round(x*255) for x in PALETTE[kind]))
        self.call("SUMaterialSetColor",[Ref,c.POINTER(Color)],ref,byref(color))
        if PALETTE[kind][3]<1:
            self.call("SUMaterialSetOpacity",[Ref,c.c_double],ref,PALETTE[kind][3])
            self.call("SUMaterialSetUseOpacity",[Ref,c.c_bool],ref,True)
        self.call("SUModelAddMaterials",[Ref,Size,PRef],model,1,byref(ref))
        return ref

    def export(self,building,path):
        model=self.ref("SUModelCreate")
        try:
            root=self.ref("SUModelGetEntities",model)
            levels=[self.named_group(root,level["name"]) for level in building.levels] if len(building.levels)>1 else [root]
            materials={}
            soft_edges=0
            for mesh in building.meshes:
                if mesh.category not in materials:
                    materials[mesh.category]=self.material(model,mesh.category)
                soft_edges+=self.group(levels[mesh.level],mesh,materials[mesh.category])
            bounds=Bounds()
            self.call("SUEntitiesGetBoundingBox",[Ref,c.POINTER(Bounds)],root,byref(bounds))
            a,b=bounds.minimum,bounds.maximum
            center=Point((a.x+b.x)/2,(a.y+b.y)/2,(a.z+b.z)/2)
            d=max(b.x-a.x,b.y-a.y,b.z-a.z)
            eye=Point(center.x+d,center.y-d*1.3,center.z+d*.85)
            up=Point(0,0,1)
            camera=self.ref("SUModelGetCamera",model)
            self.call("SUCameraSetOrientation",[Ref,PPoint,PPoint,PPoint],camera,byref(eye),byref(center),byref(up))
            self.call("SUModelSaveToFile",[Ref,c.c_char_p],model,encode(path))
        finally:
            self.call("SUModelRelease",[PRef],byref(model))
        reopened=Ref()
        self.call("SUModelCreateFromFile",[PRef,c.c_char_p],byref(reopened),encode(path))
        try:
            root=self.ref("SUModelGetEntities",reopened)
            count=Size()
            self.call("SUEntitiesGetNumGroups",[Ref,PSize],root,byref(count))
            group_count=count.value
            level_groups=[]
            if len(building.levels)>1:
                handles=(Ref*group_count)()
                self.call("SUEntitiesGetGroups",[Ref,Size,PRef,PSize],root,group_count,handles,byref(count))
                for handle in handles[:count.value]:
                    entities=self.ref("SUGroupGetEntities",Ref(handle))
                    self.call("SUEntitiesGetNumGroups",[Ref,PSize],entities,byref(count))
                    level_groups.append(count.value)
                expected=[sum(mesh.level==i for mesh in building.meshes) for i in range(len(building.levels))]
                if sorted(level_groups)!=sorted(expected):
                    raise RuntimeError("Reopened SKP has missing level or component groups.")
                group_count=sum(level_groups)
            actual=Bounds()
            self.call("SUEntitiesGetBoundingBox",[Ref,c.POINTER(Bounds)],root,byref(actual))
            delta=[round(25.4*(getattr(actual.maximum,k)-getattr(actual.minimum,k)),2) for k in ("x","y","z")]
            if group_count!=len(building.meshes) or any(v<=0 for v in delta):
                raise RuntimeError("Reopened SKP has invalid extents or missing groups.")
            return {"groups":group_count,"level_group_count":len(level_groups),"softened_planar_edges":soft_edges,"size_mm":delta,**({"planar_surfaces":self.planar_checks} if self.merge_planar else {})}
        finally:
            self.call("SUModelRelease",[PRef],byref(reopened))
