"""Shared, read-only route previews. Never contacts school or generates a sport record."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field
from functools import lru_cache
import hashlib
import io
import json
import math
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont
from .hustrun import HustError, ROUTES, TERMINAL, WEST_ROUTE_VERSION as VERSION
from .hustrun_geo import gcj_to_wgs, xy, length

ROOT=Path(__file__).resolve().parents[2]
MAP_FILE=ROOT/'packages/core/assets/hustrun/west_map.json'
ROUTE_DIR=ROOT/'third_party/hustrun/config/routes'
MAX_FILE_BYTES=8*1024*1024

@dataclass(frozen=True)
class RouteView:
    title: str
    description: str
    version: str
    points: tuple = field(repr=False)
    historical: bool = False
    distance_m: float = 0
    lap_m: float = 0
    timestamp: str = ''
    status: str = ''
    coordinate_system: str = 'GCJ-02'

    def metadata(self):
        return {'title':self.title,'description':self.description,'version':self.version,
                'historical':self.historical,'distance_m':round(self.distance_m),
                'lap_m':round(self.lap_m,1),'timestamp':self.timestamp,'status':self.status,
                'coordinate_system':self.coordinate_system,'point_count':len(self.points)}


def _json_file(path):
    if path.is_symlink() or any(p.is_symlink() for p in path.parents):
        raise HustError('路线文件不可用。')
    try:
        with path.open('rb') as f: raw=f.read(MAX_FILE_BYTES+1)
        if len(raw)>MAX_FILE_BYTES: raise ValueError()
        return json.loads(raw),hashlib.sha256(raw).hexdigest()
    except (OSError,ValueError):
        raise HustError('未留存轨迹或路线文件不可用。') from None


def _points(values):
    if not isinstance(values,list) or not 2<=len(values)<=40000:
        raise HustError('轨迹点缺失或格式异常。')
    points=[]
    for v in values:
        try:
            a,o=(v['a'],v['o']) if isinstance(v,dict) else v
            if isinstance(a,bool) or isinstance(o,bool): raise ValueError()
            a,o=float(a),float(o)
            if not (math.isfinite(a) and math.isfinite(o) and -90<=a<=90 and -180<=o<=180):raise ValueError()
        except (ValueError,TypeError,KeyError): raise HustError('轨迹坐标异常。') from None
        points.append((a,o))
    return tuple(points)


def current_route(store,qq):
    user=store.require(qq)
    route=user['route']
    if route not in ROUTES:raise HustError('路线配置不可用。')
    raw,digest=_json_file(ROUTE_DIR/f'route_{route}.json')
    points=_points(raw)
    # The execution pipeline applies the same three Chaikin passes.
    smooth=list(points)
    if smooth[0] != smooth[-1] and math.dist(xy(smooth[0]),xy(smooth[-1])) < 20:
        smooth.append(smooth[0])
    for _ in range(3):
        refined=[]
        for a,b in zip(smooth,smooth[1:]):
            refined.extend(((.75*a[0]+.25*b[0],.75*a[1]+.25*b[1]),(.25*a[0]+.75*b[0],.25*a[1]+.75*b[1])))
        if smooth[0]==smooth[-1]:refined.append(refined[0])
        else:refined=[smooth[0],*refined,smooth[-1]]
        smooth=refined
    points=tuple(smooth)
    return RouteView(ROUTES[route],'配置预览，非已完成运动；起点为路线起点，不预测最终终点。',
                     VERSION if route=='hand' else 'legacy-'+digest[:10],points,
                     distance_m=user['distance'],lap_m=length(points))


def historical_route(store,qq,job_id):
    user=store.require(qq)
    if type(job_id) is not int or job_id<=0:raise HustError('任务不存在或无权查看。')
    with closing(store.db.connect()) as conn:
        row=conn.execute('SELECT * FROM hust_jobs WHERE id=? AND bot=? AND qq=? AND revision=? AND account=?',
                         (job_id,store.bot,qq,user['revision'],user['account'])).fetchone()
    if row is None:raise HustError('任务不存在或无权查看。')
    directory=Path(store.s.data_dir)/'hustrun'/str(store.bot)/str(qq)/str(job_id)
    if directory.is_symlink() or any(p.is_symlink() for p in directory.parents):raise HustError('路线文件不可用。')
    found=[]
    for path in sorted(directory.glob('*.json'))[:20]:
        if path.name=='result.json':continue
        data,digest=_json_file(path)
        if isinstance(data,dict) and isinstance(data.get('record'),dict):found.append((data,digest))
    if not found:raise HustError('该任务未留存轨迹，不能用当前路线代替。')
    if len(found)!=1:raise HustError('留存轨迹不唯一，请先核对任务文件。')
    data,digest=found[0];record=data['record'];points=_points(record.get('points'))
    coordinate=data.get('coordinate_system','GCJ-02')
    if coordinate not in ('GCJ-02','WGS84'):raise HustError('轨迹坐标系无法识别。')
    try:distance=float(record.get('dllc') or 0)*1000
    except (TypeError,ValueError):distance=0
    if not math.isfinite(distance) or distance<0:distance=0
    return RouteView(f'任务 #{job_id} · 历史轨迹','原始留存轨迹，不代表学校已审核有效；旧记录不随路线修正移动。',
                     str(data.get('route_version') or 'legacy-'+digest[:10])[:80],points,True,distance,
                     timestamp=str(record.get('start_date',''))[:32],status=TERMINAL.get(row['state'],row['state']),
                     coordinate_system=coordinate)


def route_view(store,qq,job_id=None):
    return historical_route(store,qq,job_id) if job_id is not None else current_route(store,qq)


def caption(view):
    text=f'{view.title}\n{view.description}\n距离：{view.distance_m:g} 米'
    if not view.historical:text+=f'；基础路径长度：{view.lap_m:.1f} 米'
    if view.timestamp:text+=f'\n记录时间：{view.timestamp}（北京时间）'
    if view.status:text+=f'\n状态：{view.status}'
    return text+f'\n路线版本：{view.version}'


def _font(size):
    return ImageFont.truetype(str(ROOT/'services/steam_notifier/assets/NotoSansCJKsc-Regular.otf'),size)


def render_route(view):
    # Authorization is checked by callers before reaching this bounded memory cache.
    try: map_bytes=MAP_FILE.read_bytes()
    except OSError:map_bytes=b''
    return _render(view,map_bytes)


@lru_cache(maxsize=24)
def _render(view,map_bytes):
    image=Image.new('RGB',(1200,950),'#111923');draw=ImageDraw.Draw(image)
    draw.text((32,22),view.title,font=_font(32),fill='#f2f6ff')
    detail=(f'记录距离 {view.distance_m:g} m' if view.historical else f'设置距离 {view.distance_m:g} m · 基础路径 {view.lap_m:.1f} m')
    draw.text((32,73),detail+' · '+view.version,font=_font(20),fill='#c1d0e5')
    ps=[gcj_to_wgs(*p) for p in view.points] if view.coordinate_system=='GCJ-02' else view.points
    meters=[xy(p) for p in ps]
    xmin,xmax=min(p[0] for p in meters),max(p[0] for p in meters)
    ymin,ymax=min(p[1] for p in meters),max(p[1] for p in meters)
    scale=min(1080/max(xmax-xmin+70,180),700/max(ymax-ymin+70,180))
    cx,cy=(xmin+xmax)/2,(ymin+ymax)/2
    def point(p):
        x,y=xy(p);return (600+(x-cx)*scale,480-(y-cy)*scale)
    layer=Image.new('RGB',(1200,740),'#24313c');ld=ImageDraw.Draw(layer)
    def lp(p):
        x,y=point(p);return x,y-120
    mapped=False
    try:
        data=json.loads(map_bytes)
        a,b,c,d=data['map_bounds']
        mapped=all(a<=p[0]<=c and b<=p[1]<=d for p in ps)
        if mapped:
            for feature in data['features']:
                pp=[lp(p) for p in feature['points']];tags=feature['tags']
                if 'building' in tags:ld.polygon(pp,fill='#46515e',outline='#657285')
                elif 'highway' in tags:ld.line(pp,fill='#87919a',width=max(2,round(scale*3)))
                elif tags.get('natural')=='water':ld.polygon(pp,fill='#254d68')
                elif pp[0]==pp[-1]:ld.polygon(pp,fill='#304c43',outline='#50655a')
            ld.polygon([lp(p) for p in data['outer']],fill='#925c54',outline='#c29280')
            ld.polygon([lp(p) for p in data['inner']],fill='#345c46',outline='#93ac9a')
            if -100<lp((30.51494,114.40096))[0]<1300:
                x,y=lp((30.51494,114.40096));ld.text((x-65,y-12),'西操跑道',font=_font(23),fill='#e8f2e4')
    except (ValueError,KeyError,TypeError):mapped=False
    path=[lp(p) for p in ps]
    ld.line(path,fill='#091d23',width=9,joint='curve');ld.line(path,fill='#31e3cf',width=5,joint='curve')
    # Direction arrows along the recorded order.
    for index in sorted(set([len(path)//5,len(path)//2,len(path)*4//5])):
        a,b=path[max(0,index-2)],path[min(len(path)-1,index+2)];dx,dy=b[0]-a[0],b[1]-a[1];norm=math.hypot(dx,dy)
        if norm>1:
            dx/=norm;dy/=norm;x,y=path[index]
            ld.polygon([(x+9*dx,y+9*dy),(x-6*dx-5*dy,y-6*dy+5*dx),(x-6*dx+5*dy,y-6*dy-5*dx)],fill='#ffffff')
    for p,label,color in [(path[0],'起','#087c72')]+([(path[-1],'终','#b84364')] if view.historical else []):
        x,y=p;ld.ellipse((x-18,y-18,x+18,y+18),fill=color,outline='white',width=2)
        ld.text((x-10,y-13),label,font=_font(20),fill='white')
    image.paste(layer,(0,120));draw=ImageDraw.Draw(image)
    draw.line((35,825,35+50*scale,825),fill='white',width=3)
    draw.text((35,790),'50 m',font=_font(16),fill='white')
    draw.text((1110,137),'北 ↑',font=_font(20),fill='white')
    note='© OpenStreetMap contributors · ODbL 1.0 · 离线矢量底图' if mapped else '无底图轨迹示意 · 不能据此确认地理位置'
    draw.text((30,870),note,font=_font(18),fill='#bed0e0')
    footer=(view.timestamp+' 北京时间 · 原始留存轨迹') if view.historical else '配置预览，非已完成运动 · 未预测终点'
    draw.text((30,903),footer,font=_font(18),fill='#bed0e0')
    output=io.BytesIO();image.save(output,'PNG');return output.getvalue()
