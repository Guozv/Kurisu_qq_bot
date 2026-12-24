"""Reproducibly trace the west track using OSM inner/outer boundaries; no school API."""
import hashlib
import json
import math
from pathlib import Path
import xml.etree.ElementTree as ET
import httpx
from packages.core.hustrun_geo import xy, latlon, inside, wgs_to_gcj

ROOT=Path(__file__).resolve().parents[1]
ASSETS=ROOT/'packages/core/assets/hustrun'
SOURCE='https://www.openstreetmap.org/api/0.6/map'

def main():
    response=httpx.get(SOURCE,params={'bbox':'114.3990,30.5090,114.4160,30.5180'},timeout=60,follow_redirects=True)
    response.raise_for_status()
    root=ET.fromstring(response.content)
    nodes={n.get('id'):(float(n.get('lat')),float(n.get('lon'))) for n in root.findall('node')}
    ways={w.get('id'):w for w in root.findall('way')}
    def points(w): return [nodes[n.get('ref')] for n in w.findall('nd') if n.get('ref') in nodes]
    inner=[xy(p) for p in points(ways['1023639997'])]
    outer=[xy(p) for p in points(ways['1023639998'])]
    # A three-metre outward offset of the surveyed inner edge. Dense samples
    # preserve straightaways and bends instead of fitting an ellipse.
    signed=sum(a[0]*b[1]-b[0]*a[1] for a,b in zip(inner,inner[1:]))
    verts=inner[:-1]; offset=[]
    for i,p in enumerate(verts):
        prev,nxt=verts[i-1],verts[(i+1)%len(verts)]
        normals=[]
        for a,b in ((prev,p),(p,nxt)):
            dx,dy=b[0]-a[0],b[1]-a[1];d=math.hypot(dx,dy)
            normals.append((dy/d,-dx/d) if signed>0 else (-dy/d,dx/d))
        nx,ny=normals[0][0]+normals[1][0],normals[0][1]+normals[1][1]
        norm=math.hypot(nx,ny);nx/=norm;ny/=norm
        distance=3/max(.5,nx*normals[0][0]+ny*normals[0][1])
        offset.append((p[0]+distance*nx,p[1]+distance*ny))
    offset.append(offset[0]);route=[]
    for a,b in zip(offset,offset[1:]):
        count=max(1,math.ceil(math.dist(a,b)/2))
        for i in range(count):
            p=(a[0]+(b[0]-a[0])*i/count,a[1]+(b[1]-a[1])*i/count)
            assert inside(p,outer) and not inside(p,inner), 'Outside actual track'
            route.append(latlon(p))
    route.append(route[0])
    route_file=ROOT/'third_party/hustrun/config/routes/route_hand.json'
    gcj=[[round(v,7) for v in wgs_to_gcj(*p)] for p in route]
    features=[]
    for w in root.findall('way'):
        tags={t.get('k'):t.get('v') for t in w.findall('tag')}
        if not any(k in tags for k in ('building','highway','leisure','sport','natural','waterway')): continue
        ps=points(w)
        if len(ps)<2:continue
        features.append({'points':ps,'tags':{k:v for k,v in tags.items() if k in ('building','highway','leisure','sport','natural','waterway','name')}})
    metadata={'version':'west-hand-v1','coordinate_system':'GCJ-02','map_coordinate_system':'WGS84',
              'source':'https://www.openstreetmap.org/relation/13706666',
              'attribution':'© OpenStreetMap contributors · ODbL 1.0',
              'map_bounds':[30.509,114.399,30.518,114.416],
              'inner':points(ways['1023639997']),'outer':points(ways['1023639998']),
              'features':features,'label':'华中科技大学 · 西操',
              'method':'OSM inner edge, outward 3 m; retain hand-traced straightaways and bends',
              'original_hand_sha256':(json.loads((ASSETS/'west_map.json').read_text()).get('original_hand_sha256') if (ASSETS/'west_map.json').exists() else hashlib.sha256(route_file.read_bytes()).hexdigest())}
    ASSETS.mkdir(parents=True,exist_ok=True)
    (ASSETS/'west_map.json').write_text(json.dumps(metadata,ensure_ascii=False,separators=(',',':')))
    route_file.write_text(json.dumps(gcj,separators=(',',':'))+'\n')
    print('route_points',len(gcj),'map_features',len(features))

if __name__=='__main__':main()
