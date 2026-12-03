"""Make shared 3D geometry from a measured image-space floor plan."""
from collections import defaultdict
from dataclasses import dataclass, field
from math import atan2, copysign, cos, hypot, isfinite, pi, radians, sin

from shapely import constrained_delaunay_triangles, make_valid, union_all
from shapely.geometry import GeometryCollection, LineString, Point, Polygon, box
from shapely.affinity import rotate, scale as stretch, translate
from shapely.geometry.polygon import orient


def positive(value, name):
    if isinstance(value,bool) or not isinstance(value,(int,float)) or not isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be positive.")
    return value


def point(p):
    if len(p)!=2 or any(not isinstance(v,(int,float)) or not isfinite(v) for v in p):
        raise ValueError(f"Invalid point: {p}")
    return p


def furniture_layout(item):
    """Use the same local axes and rotation as the two-dimensional symbols."""
    if "center" in item:
        if "box" in item:
            raise ValueError("Use either center and size or box for furniture.")
        cx,cy=point(item["center"])
        w,d=(positive(value,"furniture size") for value in item["size"])
        angle=item.get("rotation",0)
    else:
        x0,y0,x1,y1=region(item["box"]).bounds
        w,d=x1-x0,y1-y0
        cx,cy=(x0+x1)/2,(y0+y1)/2
        angle=item.get("rotation",90 if item["type"]=="cabinet" and d>1.55*w else 0)
        if angle not in (0,90,180,270):
            raise ValueError("Angled furniture requires center and size.")
        if angle in (90,270):
            w,d=d,w
    if not isinstance(angle,(int,float)) or not isfinite(angle):
        raise ValueError("Invalid furniture rotation.")
    return cx,cy,w,d,angle


def region(data):
    if isinstance(data,dict):
        raw=Polygon(data["outer"],data.get("holes",[]))
    elif len(data)==4 and isinstance(data[0],(int,float)):
        if data[0]>=data[2] or data[1]>=data[3]:
            raise ValueError("Invalid rectangle.")
        raw=box(*data)
    else:
        raw=Polygon(data)
    if raw.is_empty or not raw.is_valid or raw.area<=0:
        raise ValueError("A wall or slab region is invalid. Check all rings and their holes.")
    return raw


def polygons(shape):
    if shape.geom_type == "Polygon":
        if not shape.is_empty:
            yield orient(shape,sign=1)
    else:
        for part in getattr(shape,"geoms",()):
            yield from polygons(part)


def curve(spec):
    t=positive(spec["thickness"],"curved wall thickness")
    if "center" in spec:
        x,y=point(spec["center"])
        r=positive(spec["radius"],"radius")
        if r<=t/2:
            raise ValueError("Curved wall radius must exceed half its thickness.")
        points=[(x+r*cos(i*pi/48),y+r*sin(i*pi/48)) for i in range(97)]
    else:
        (ax,ay),(bx,by),(cx,cy)=map(point,spec["points"])
        d=2*(ax*(by-cy)+bx*(cy-ay)+cx*(ay-by))
        if abs(d)<1e-8:
            raise ValueError("Curved wall requires three non-collinear points.")
        a,b,c=ax*ax+ay*ay,bx*bx+by*by,cx*cx+cy*cy
        x=(a*(by-cy)+b*(cy-ay)+c*(ay-by))/d
        y=(a*(cx-bx)+b*(ax-cx)+c*(bx-ax))/d
        r=hypot(ax-x,ay-y)
        start,middle,end=(atan2(v-y,u-x) for u,v in [(ax,ay),(bx,by),(cx,cy)])
        sweep=(end-start)%(2*pi)
        if (middle-start)%(2*pi)>sweep:
            sweep-=2*pi
        segments=max(8,round(abs(sweep)*r/max(.2,min(2,t/4))))
        if segments>1500:
            segments=1500
        points=[(x+r*cos(start+sweep*i/segments),y+r*sin(start+sweep*i/segments)) for i in range(segments+1)]
    return LineString(points).buffer(t/2,cap_style=2)


@dataclass
class Mesh:
    name: str
    category: str
    level: int
    faces: list = field(default_factory=list)


class Building:
    furniture = {"bed":(480,"soft"),"sofa":(780,"soft"),"chair":(780,"soft"),
                 "armchair":(780,"soft"),"table":(740,"table"),"dining-round":(740,"table"),
                 "cabinet":(2100,"cabinet"),"sink":(850,"fixture"),"toilet":(430,"fixture"),
                 "tub":(560,"fixture"),"stove":(850,"fixture"),"bench":(450,"wood"),
                 "display-case":(960,"wood"),"pedestal":(800,"wood"),"laundry":(890,"fixture"),
                 "shower":(2050,"fixture"),"plant":(700,"plant")}
    def __init__(self, doc):
        self.meshes=[]
        self.levels=[]
        self.door_views=[]
        self.warnings=[]
        self.assumptions=[]
        self.accepted={"doors":0,"windows":0}
        scale=doc.get("scale")
        if scale:
            self.scale=positive(scale["mm"],"scale.mm")/positive(hypot(*(b-a for a,b in zip(point(scale["a"]),point(scale["b"])))),"scale span")
        elif doc.get("units")=="mm":
            self.scale=1
        else:
            raise ValueError("Provide a calibrated scale or units=mm before building a 3D model.")
        origin=doc.get("origin")
        levels=doc.get("levels",[doc])
        if not isinstance(levels,list) or not levels:
            raise ValueError("Provide at least one level.")
        first=levels[0]
        if origin is None:
            first_shapes=[region(x) for x in first.get("walls",[]) + first.get("wall_regions",[])]
            if not first_shapes:
                raise ValueError("Provide origin for a plan with no straight walls.")
            origin=(min(s.bounds[0] for s in first_shapes),max(s.bounds[3] for s in first_shapes))
        self.origin=point(origin)
        self.ranges=[]
        for i,level in enumerate(levels,1):
            self.build_level(level,i)
        if not self.meshes:
            raise ValueError("No usable 3D geometry.")

    def xyz(self,p,z):
        return (round((p[0]-self.origin[0])*self.scale,6),
                round((self.origin[1]-p[1])*self.scale,6),round(z,6))

    def mesh(self,name,category,level):
        m=Mesh(name,category,level)
        self.meshes.append(m)
        return m

    def cap(self,mesh,shape,z,up):
        for p in polygons(shape):
            for t in constrained_delaunay_triangles(p).geoms:
                vertices=list(orient(t,sign=1).exterior.coords)[:-1]
                mesh.faces.append(tuple(self.xyz(v,z) for v in (vertices[::-1] if up else vertices)))

    def sides(self,mesh,shape,bottom,top):
        for p in polygons(shape):
            for ring in (p.exterior,*p.interiors):
                for a,b in zip(ring.coords,list(ring.coords)[1:]):
                    if hypot(b[0]-a[0],b[1]-a[1])*self.scale<.04:
                        continue
                    mesh.faces.append((self.xyz(b,bottom),self.xyz(a,bottom),self.xyz(a,top),self.xyz(b,top)))

    def extrude(self,mesh,shape,bottom,top):
        self.cap(mesh,shape,bottom,False)
        self.sides(mesh,shape,bottom,top)
        self.cap(mesh,shape,top,True)

    def furniture_shape(self,mesh,item,layout,elevation,h):
        kind=item["type"]
        cx,cy,w,d,angle=layout
        if kind=="bed":
            shapes=[(box(.02,.03,.98,.98),0,.24),(box(.06,.09,.94,.96),.24,.75),
                    (box(.02,.01,.98,.09),.24,1.38),(box(.12,.11,.47,.28),.75,.92),
                    (box(.53,.11,.88,.28),.75,.92)]
            # Keep the headboard within the declared height.
            shapes=[(solid,low,min(top,1)) for solid,low,top in shapes]
        elif kind in {"table","dining-round","bench"}:
            top=stretch(Point(.5,.5).buffer(1,quad_segs=12),.5,.5) if kind=="dining-round" else box(0,0,1,1)
            if kind=="dining-round":
                legs=[(box(.40,.40,.60,.60),0,.93)]
            else:
                legs=[(box(x,y,x+.09,y+.11),0,.93) for x in (.10,.81) for y in (.12,.77)]
            shapes=legs+[(top,.93,1)]
        elif kind in {"sofa","armchair","chair"}:
            shapes=[(box(.03,.04,.97,.96),0,.49),(box(.11,.10,.89,.27),.49,1),
                    (box(.13,.27,.87,.93),.49,.60)]
            if kind=="sofa":
                shapes[-1:]=[(box(.13+i*.25,.27,.36+i*.25,.93),.49,.63) for i in range(3)]
            if kind!="chair":
                shapes.extend([(box(x,.12,x+.11,.91),.49,.78) for x in (.02,.87)])
        elif kind=="cabinet":
            modules=max(1,min(18,round(w/max(d*.8,1))))
            gap=min(.014,4/(w*self.scale))
            shapes=[(box(.04,.05,.96,.92),0,.05),(box(0,0,1,.95),.05,1)]
            shapes.extend((box(i/modules+gap,.95,(i+1)/modules-gap,1),.055,.985)
                          for i in range(modules) if (i+1)/modules-i/modules>2*gap)
        elif kind=="plant":
            pot=stretch(Point(.5,.5).buffer(1,quad_segs=8),.22,.22)
            canopy=stretch(Point(.5,.5).buffer(1,quad_segs=8),.48,.48)
            shapes=[(pot,0,.42),(canopy,.42,1)]
        elif kind=="shower":
            shapes=[(box(0,0,1,1),0,.04),(box(0,0,.045,1),.04,1),
                    (box(.045,0,1,.045),.04,1)]
        else:
            shapes=[(box(0,0,1,1),0,1)]
        accents={}
        if kind=="bed":
            accents[2]=self.mesh(mesh.name+" 床头板","soft_trim",mesh.level)
            pillows=self.mesh(mesh.name+" 枕头","linen",mesh.level)
            accents.update({3:pillows,4:pillows})
        elif kind in {"sofa","armchair","chair"}:
            accents[1]=self.mesh(mesh.name+" 靠背","soft_trim",mesh.level)
        for i,(shape,low,high) in enumerate(shapes):
            plan=translate(stretch(shape,w,d,origin=(0,0)),cx-w/2,cy-d/2)
            plan=rotate(plan,angle,origin=(cx,cy))
            self.extrude(accents.get(i,mesh),plan,elevation+h*low,elevation+h*high)

    def door(self,name,spec,a,b,span,cut,walls,elevation,height,level):
        kind=spec.get("kind","hinged")
        if kind=="opening":
            return
        axis=LineString([a,b])
        ux,uy=(b[0]-a[0])/span,(b[1]-a[1])/span
        nx,ny=-uy,ux
        thickness_mm=positive(spec.get("leaf_thickness_mm",min(36,span*self.scale/6)),"leaf_thickness_mm")
        if thickness_mm>span*self.scale/3:
            raise ValueError(f"{name}：门扇厚度与洞口宽度不符")
        thickness=thickness_mm/self.scale
        if "leaf_segments" in spec:
            if not spec["leaf_segments"]:
                raise ValueError(f"{name}：leaf_segments 为空，请填写门扇或指定无门扇洞口")
            panels=[]
            for start,end in spec["leaf_segments"]:
                leaf_axis=LineString([point(start),point(end)])
                if leaf_axis.length*self.scale<30:
                    raise ValueError(f"{name}：门扇线段太短")
                panels.append(leaf_axis.buffer(thickness/2,cap_style=2))
        elif kind=="sliding":
            offset=thickness*.62
            panels=[translate(LineString([axis.interpolate(start,normalized=True),
                                          axis.interpolate(end,normalized=True)]),
                              nx*side*offset,ny*side*offset).buffer(thickness/2,cap_style=2)
                    for start,end,side in ((.015,.57,-1),(.43,.985,1))]
        elif kind in ("hinged","double"):
            direction={"up":(0,-1),"down":(0,1),"left":(-1,0),"right":(1,0)}.get(spec.get("swing"))
            turn=nx*direction[0]+ny*direction[1] if direction else 0
            if abs(turn)<.4:
                self.warnings.append(f"{name}：缺少有效开门方向，仅生成洞口")
                return
            reach=span*(.5 if kind=="double" else 1)
            panels=[]
            for (x,y),inside in ((a,1),(b,-1)) if kind=="double" else ((a,1),):
                x,y=x+ux*inside*thickness*.65,y+uy*inside*thickness*.65
                opened=LineString([(x,y),(x+nx*(reach-thickness)*copysign(1,turn),
                                          y+ny*(reach-thickness)*copysign(1,turn))])
                panels.append(opened.buffer(thickness/2,cap_style=2))
        else:
            self.warnings.append(f"{name}：未知门型 {kind}，仅生成洞口")
            return

        midpoint=((a[0]+b[0])/2,(a[1]+b[1])/2)
        self.door_views.append({"name":name,"level":level,"a":self.xyz(a,elevation),
                                "b":self.xyz(b,elevation),"center":self.xyz(midpoint,elevation+height/2),
                                "height_mm":height})
        clearance=min(10,height/20)
        remaining_walls=walls.difference(cut)
        for i,panel in enumerate(panels,1):
            overlap=panel.intersection(remaining_walls).area/panel.area
            if overlap>.13:
                self.warnings.append(f"{name} 扇 {i}：与墙体重叠 {overlap:.0%}，请复核平面")
            door_type={"sliding":"推拉门","folding":"折叠门"}.get(kind,"平开门")
            leaf=self.mesh(f"{name} {door_type} 扇 {i}","door",level)
            self.extrude(leaf,panel,elevation+clearance,elevation+height-clearance)

    def window(self,name,axis,span,depth,bottom,top,level):
        rail=min(35,span*self.scale/4,(top-bottom)/4)
        ratio=rail/(span*self.scale)
        glass_axis=LineString([axis.interpolate(ratio,normalized=True),
                              axis.interpolate(1-ratio,normalized=True)])
        frame_depth=min(30/self.scale,depth/4)
        frame=self.mesh(name+" 窗框","frame",level)
        full=axis.buffer(frame_depth,cap_style=2)
        self.extrude(frame,full,bottom,bottom+rail)
        self.extrude(frame,full,top-rail,top)
        jambs=full.difference(glass_axis.buffer(frame_depth,cap_style=2))
        self.extrude(frame,jambs,bottom+rail,top-rail)
        glazing=self.mesh(name+" 玻璃","glass",level)
        panel=glass_axis.buffer(min(9/self.scale,frame_depth/2),cap_style=2)
        self.extrude(glazing,panel,bottom+rail,top-rail)

    def build_level(self,level,index):
        name=str(level.get("name",f"第 {index} 层"))
        if index>1 and "elevation_mm" not in level:
            raise ValueError("Every upper level needs elevation_mm.")
        elevation=level.get("elevation_mm",0)
        if not isinstance(elevation,(int,float)) or not isfinite(elevation):
            raise ValueError("Invalid elevation_mm.")
        settings=level.get("model3d",{})
        def dimension(key,default):
            if key not in settings:
                self.assumptions.append(f"{name}：{key} 使用默认 {default} mm")
            return positive(settings.get(key,default),key)

        height=dimension("wall_height_mm",2800)
        if any(elevation<high and elevation+height>low for low,high in self.ranges):
            raise ValueError("Levels have overlapping wall heights. Check the elevations.")
        self.ranges.append((elevation,elevation+height))
        level_info={"name":name,"elevation_mm":elevation,"wall_height_mm":height,
                    "openings":{"doors":0,"windows":0}}
        self.levels.append(level_info)
        level_id=index-1
        solid=union_all([region(x) for x in level.get("walls",[]) + level.get("wall_regions",[])]
                        +[curve(x) for x in level.get("curved_walls",[])])
        if solid.is_empty:
            raise ValueError(f"{name} has no wall geometry.")
        solid=make_valid(solid)
        host_walls=solid
        openings=[]
        doors=level.get("doors",[])
        features=level.get("features",[])
        partition_doors={}
        for i,feature in enumerate(features,1):
            for index in feature.get("door_indices",[]):
                if (feature["kind"]!="partition" or type(index) is not int
                        or not 1<=index<=len(doors) or index in partition_doors):
                    raise ValueError(f"{name}：构件 {i} 的 door_indices 无效或重复")
                partition_doors[index]=i
        windows=level.get("windows",[])
        door_height=dimension("door_height_mm",2100) if doors else 0
        sill=dimension("window_sill_mm",900) if windows else 0
        window_height=dimension("window_height_mm",1200) if windows else 0
        frame_depth=positive(settings.get("wall_probe_mm",500),"wall_probe_mm")/self.scale
        for is_window, entries in ((False,doors),(True,windows)):
            for i,o in enumerate(entries,1):
                if not is_window and i in partition_doors:
                    continue
                key=f"{name} {'窗' if is_window else '门'} {i}"
                a,b=map(point,(o["a"],o["b"]) if is_window else (o["hinge"],o["closed"]))
                span=hypot(b[0]-a[0],b[1]-a[1])
                if span*self.scale<100:
                    self.warnings.append(f"{key}：洞口宽度不足 100 mm，跳过")
                    continue
                width=o.get("cut_depth_mm")
                depth=positive(width,"cut_depth_mm")/self.scale if width is not None else frame_depth
                axis=LineString([a,b])
                center=axis.interpolate(.5,normalized=True)
                center_strip=axis.buffer(depth/2,cap_style=2)
                probe_tolerance=.01/self.scale
                dx,dy=(b[0]-a[0])/span,(b[1]-a[1])/span
                normal=(-dy,dx)
                probe=min(35/self.scale,span/7)
                sections=[]
                for x,y in ((a[0]-dx*probe,a[1]-dy*probe),(b[0]+dx*probe,b[1]+dy*probe)):
                    line=LineString([(x+normal[0]*d,y+normal[1]*d) for d in (-depth/2,depth/2)])
                    hit=line.intersection(host_walls)
                    pieces=[hit] if hit.geom_type=="LineString" else getattr(hit,"geoms",())
                    spans=[]
                    for g in pieces:
                        if g.geom_type=="LineString" and g.length*self.scale>30:
                            offsets=[(u-x)*normal[0]+(v-y)*normal[1] for u,v in g.coords]
                            spans.append((min(offsets),max(offsets)))
                    if spans:
                        sections.append(min(spans,key=lambda v:abs(sum(v))))
                bottom=o.get("sill_mm",sill) if is_window else 0
                if not isinstance(bottom,(int,float)) or not isfinite(bottom):
                    raise ValueError(f"{key}: invalid sill height")
                top=bottom+positive(o.get("height_mm",window_height if is_window else door_height),"opening height")
                if not 0<=bottom<top<=height:
                    self.warnings.append(f"{key}：高度超出墙体范围，跳过")
                    continue
                if "opening_region" in o:
                    cut=region(o["opening_region"])
                    if not cut.buffer(probe_tolerance).covers(axis):
                        raise ValueError(f"{key}：opening_region 未覆盖洞口轴线")
                    # The user supplied the wall band from CAD; never widen it to the probe.
                    # Require bearing immediately outside both ends, in the same band.
                    support=min(75/self.scale,span/5)
                    end_patches=[translate(cut,dx*sign*support,dy*sign*support).difference(cut)
                                 for sign in (-1,1)]
                    if any(p.is_empty or p.intersection(host_walls).area<p.area*.1 for p in end_patches):
                        self.warnings.append(f"{key}：CAD 洞口轮廓缺少双侧接墙，跳过")
                        continue
                    center_strip=cut
                    solid=union_all([solid,cut])
                elif len(sections)<2 and not (o.get("allow_open_end") and center.distance(host_walls)*self.scale<60):
                    self.warnings.append(f"{key}：缺少可靠宿主墙或墙垛，跳过")
                    continue
                if "opening_region" not in o and len(sections)==2:
                    complete=[(low,high) for low,high in sections
                              if low>-depth/2+probe_tolerance and high<depth/2-probe_tolerance]
                    if len(complete)<2:
                        # At a junction one probe can follow a perpendicular wall.
                        # The opposite jamb can establish the cut only across an existing gap.
                        if len(complete)==1:
                            jlo,jhi=complete[0]
                            inset=min(50/self.scale,span/4)
                            gap=LineString([axis.interpolate(inset),axis.interpolate(span-inset)])
                            if all(low<=jlo+probe_tolerance and high>=jhi-probe_tolerance
                                   for low,high in sections) and not gap.buffer(probe_tolerance).intersects(host_walls):
                                center_strip=Polygon([(x+normal[0]*side,y+normal[1]*side)
                                    for (x,y),side in ((a,jlo),(b,jlo),(b,jhi),(a,jhi))])
                            else:
                                complete=[]
                        if not complete:
                            self.warnings.append(f"{key}：探测深度未覆盖墙厚，请增大 cut_depth_mm，跳过")
                            continue
                    lo=max(s[0] for s in sections)
                    hi=min(s[1] for s in sections)
                    if (hi-lo)*self.scale<35:
                        self.warnings.append(f"{key}：两端墙垛厚度区间不对齐，跳过")
                        continue
                    bridge=Polygon([(x+normal[0]*d+dx*e,y+normal[1]*d+dy*e)
                        for (x,y),d,e in ((a,lo,-probe),(b,lo,probe),(b,hi,probe),(a,hi,-probe))])
                    solid=union_all([solid,bridge])
                    # Follow the common jamb band instead of cutting the entire probe width.
                    # This preserves intersecting walls and returns beside a door or window.
                    margin=.15/self.scale
                    center_strip=Polygon([(x+normal[0]*d,y+normal[1]*d)
                        for (x,y),d in ((a,lo-margin),(b,lo-margin),(b,hi+margin),(a,hi+margin))])
                openings.append((bottom,top,center_strip))
                kind="windows" if is_window else "doors"
                self.accepted[kind]+=1
                level_info["openings"][kind]+=1
                if is_window:
                    self.window(key,axis,span,depth,elevation+bottom,elevation+top,level_id)
                else:
                    self.door(key,o,a,b,span,center_strip,host_walls,elevation,top,level_id)
        breaks=sorted({0,height,*(v for low,high,_ in openings for v in (low,high))})
        walls=self.mesh(name+" 墙体","wall",level_id)
        old=GeometryCollection()
        for low,high in zip(breaks,breaks[1:]):
            cuts=union_all([p for a,b,p in openings if a<=low and b>=high])
            section=solid.difference(cuts)
            self.cap(walls,section.difference(old),elevation+low,False)
            self.cap(walls,old.difference(section),elevation+low,True)
            self.sides(walls,section,elevation+low,elevation+high)
            old=section
        self.cap(walls,old,elevation+height,True)
        parapets=level.get("parapet_regions",[])
        rails=level.get("rails",[])
        if parapets or rails:
            if "parapet_height_mm" not in settings:
                self.warnings.append(f"{name}：缺少 parapet_height_mm，未建栏板")
            else:
                rail_height=dimension("parapet_height_mm",1050)
                shapes=list(map(region,parapets))
                if rails:
                    rail_width=dimension("rail_thickness_mm",90)/self.scale
                    shapes.extend(LineString(list(map(point,rail))).buffer(
                        rail_width/2,cap_style=2,join_style=2) for rail in rails)
                parapet=self.mesh(name+" 阳台栏板","parapet",level_id)
                self.extrude(parapet,union_all(shapes),elevation,elevation+rail_height)
        for i,feature in enumerate(features,1):
            kind=feature["kind"]
            kinds={"column":"柱","partition":"展墙","exhibit":"展陈","stair":"楼梯"}
            if kind not in kinds:
                raise ValueError(f"{name}：未知构件类型 {kind}")
            key=f"{name} {feature.get('name',kinds[kind])} {i}"
            parts=feature["parts"]
            if not parts:
                raise ValueError(f"{key}：构件为空")
            group=self.mesh(key,kind,level_id)
            footprints=[]
            for part in parts:
                low=part.get("base_mm",0)
                if not isinstance(low,(int,float)) or not isfinite(low):
                    raise ValueError(f"{key}：无效构件底标高")
                top=low+positive(part["height_mm"],"feature height")
                footprint=region(part["region"])
                self.extrude(group,footprint,elevation+low,elevation+top)
                footprints.append((footprint,low,top))
            for index in feature.get("door_indices",[]):
                spec=doors[index-1]
                door_key=f"{name} 门 {index}"
                height=positive(spec.get("height_mm",door_height),"partition door height")
                host=union_all([shape for shape,low,top in footprints if low<=0 and top>=height])
                a,b=map(point,(spec["hinge"],spec["closed"]))
                axis=LineString([a,b])
                if (axis.length*self.scale<100 or host.is_empty
                        or max(Point(a).distance(host),Point(b).distance(host))*self.scale>60
                        or axis.intersection(host).length*self.scale>20):
                    self.warnings.append(f"{door_key}：隔断门未对齐双侧门垛或净空，跳过")
                    continue
                self.accepted["doors"]+=1
                level_info["openings"]["doors"]+=1
                level_info["partition_doors"]=level_info.get("partition_doors",0)+1
                self.door(door_key,spec,a,b,axis.length,GeometryCollection(),
                          union_all([host_walls,host]),elevation,height,level_id)
            if feature.get("estimated_height"):
                self.assumptions.append(f"{key}：构件高度或踏步高程为估算")
        slabs=level.get("floor_regions",[])
        if slabs:
            thick=dimension("slab_thickness_mm",150)
            floor=self.mesh(name+" 楼板","floor",level_id)
            self.extrude(floor,union_all(list(map(region,slabs))),elevation-thick,elevation)
        else:
            self.warnings.append(f"{name}：未提供楼板边界，保持地面开放以免填掉挑空或庭院。")
        if any(i.get('type') in self.furniture and 'height_mm' not in i for i in level.get('items',[])):
            self.assumptions.append(f"{name}：未注明高度的家具使用类型默认高度")
        for i,item in enumerate(level.get("items",[]),1):
            kind=item.get("type")
            if kind not in self.furniture:
                self.warnings.append(f"{name} 家具 {i}（{kind}）：类型不受支持，未建模")
                continue
            default,category=self.furniture[kind]
            h=positive(item.get("height_mm",default),"furniture height")
            try:
                layout=furniture_layout(item)
            except (ValueError, KeyError, TypeError) as exc:
                raise ValueError(f"{name} 家具 {i}（{kind}）：{exc}") from exc
            cx,cy,w,d,angle=layout
            footprint=rotate(box(cx-w/2,cy-d/2,cx+w/2,cy+d/2),angle,origin=(cx,cy))
            if footprint.intersection(host_walls).area>footprint.area*.13:
                self.warnings.append(f"{name} 家具 {i}（{kind}）：与墙体明显重叠，未建模")
                continue
            names={"cabinet":"柜体","table":"桌子","dining-round":"圆餐桌"}
            item_mesh=self.mesh(f"{name} {item.get('name',names.get(kind,kind))} {i}",category,level_id)
            self.furniture_shape(item_mesh,item,layout,elevation,h)
        filtered=[mesh for mesh in self.meshes if mesh.faces]
        self.meshes[:]=filtered
