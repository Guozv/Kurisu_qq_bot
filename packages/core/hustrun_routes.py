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
import sys
from PIL import Image, ImageDraw, ImageFont
from .hustrun import HustError, ROUTES, TERMINAL, WEST_ROUTE_VERSION as VERSION
from .hustrun_geo import gcj_to_wgs, xy, length

ROOT=Path(__file__).resolve().parents[2]
MAP_FILE=ROOT/'packages/core/assets/hustrun/west_map.json'
ROUTE_DIR=ROOT/'third_party/hustrun/config/routes'
UPSTREAM_DIR=ROOT/'third_party/hustrun'
MAX_FILE_BYTES=8*1024*1024


def _upstream_generator():
    upstream=str(UPSTREAM_DIR)
    if upstream not in sys.path:
        sys.path.insert(0,upstream)
    from hustrun import generator
    return generator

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
    generator_version: str = ''
    perturbation_m: float | None = None
    preview_points: tuple = field(default=(), repr=False)

    def metadata(self):
        return {'title':self.title,'description':self.description,'version':self.version,
                'route_version':self.version,'generator_version':self.generator_version,
                'perturbation_m':self.perturbation_m,'historical':self.historical,
                'distance_m':round(self.distance_m),'lap_m':round(self.lap_m,1),
                'timestamp':self.timestamp,'status':self.status,
                'coordinate_system':self.coordinate_system,'point_count':len(self.points),
                'preview_point_count':len(self.preview_points)}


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
    raw_points=_points(raw)
    gen=_upstream_generator()
    # Build once so preview geometry and execution share the exact same three Chaikin passes.
    geometry=gen.build_geometry(raw_points)
    preview_seed=int.from_bytes(
        hashlib.sha256(f"{route}:{user['distance']}:{gen.PERTURBATION_MODE}".encode()).digest()[:8],
        'big',
    )
    preview_pts=gen.preview_route_points(
        geometry,
        target_distance_m=user['distance'],
        seed=preview_seed,
        perturbation_m=gen.DEFAULT_PERTURBATION_M,
    )
    return RouteView(
        ROUTES[route],
        f'配置预览（含上传扰动效果示意 ±{gen.DEFAULT_PERTURBATION_M:g} m），非已完成运动；实际上传每次重新随机生成，不预测最终终点。',
        VERSION if route=='hand' else 'legacy-'+digest[:10],
        geometry.points,
        distance_m=user['distance'],
        lap_m=length(geometry.points),
        generator_version=gen.PERTURBATION_MODE,
        perturbation_m=gen.DEFAULT_PERTURBATION_M,
        preview_points=preview_pts,
    )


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
    generator_version=str(data.get('generator_version') or data.get('perturbation_mode') or '')[:80]
    raw_pert=data.get('perturbation_m')
    perturbation_m=None
    if isinstance(raw_pert,(int,float)) and not isinstance(raw_pert,bool) and math.isfinite(raw_pert) and raw_pert>=0:
        perturbation_m=float(raw_pert)
    return RouteView(f'任务 #{job_id} · 历史轨迹','原始留存轨迹，不代表学校已审核有效；旧记录不随路线修正移动。',
                     str(data.get('route_version') or 'legacy-'+digest[:10])[:80],points,True,distance,
                     timestamp=str(record.get('start_date',''))[:32],status=TERMINAL.get(row['state'],row['state']),
                     coordinate_system=coordinate,generator_version=generator_version,perturbation_m=perturbation_m)


def route_view(store,qq,job_id=None):
    return historical_route(store,qq,job_id) if job_id is not None else current_route(store,qq)


def caption(view):
    text=f'{view.title}\n{view.description}\n距离：{view.distance_m:g} 米'
    if not view.historical:text+=f'；基础路径长度：{view.lap_m:.1f} 米'
    if view.timestamp:text+=f'\n记录时间：{view.timestamp}（北京时间）'
    if view.status:text+=f'\n状态：{view.status}'
    text+=f'\n路线模板：{view.version}'
    if view.generator_version:
        text+=f'\n生成逻辑：{view.generator_version}'
        if view.perturbation_m is not None and view.perturbation_m>0:
            text+=f'（±{view.perturbation_m:g} m）'
    return text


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
    if view.historical:
        detail=f'记录距离 {view.distance_m:g} m · 模板 {view.version}'
    else:
        detail=f'设置距离 {view.distance_m:g} m · 基础路径 {view.lap_m:.1f} m · 模板 {view.version}'
    if view.generator_version:
        detail+=f' · 生成 {view.generator_version}'
    draw.text((32,73),detail,font=_font(20),fill='#c1d0e5')
    to_wgs=(lambda p:gcj_to_wgs(*p)) if view.coordinate_system=='GCJ-02' else (lambda p:p)
    ps=[to_wgs(p) for p in view.points]
    preview_ps=[to_wgs(p) for p in view.preview_points] if (not view.historical and view.preview_points) else []
    all_ps=ps+preview_ps
    meters=[xy(p) for p in all_ps]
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
        mapped=all(a<=p[0]<=c and b<=p[1]<=d for p in all_ps)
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
    base_path=[lp(p) for p in ps]
    if preview_ps:
        preview_path=[lp(p) for p in preview_ps]
        ld.line(base_path,fill='#7f98ab',width=2,joint='curve')
        ld.line(preview_path,fill='#091d23',width=7,joint='curve')
        ld.line(preview_path,fill='#31e3cf',width=4,joint='curve')
    else:
        ld.line(base_path,fill='#091d23',width=9,joint='curve')
        ld.line(base_path,fill='#31e3cf',width=5,joint='curve')
    # Direction arrows along the recorded/base order.
    for index in sorted(set([len(base_path)//5,len(base_path)//2,len(base_path)*4//5])):
        a,b=base_path[max(0,index-2)],base_path[min(len(base_path)-1,index+2)];dx,dy=b[0]-a[0],b[1]-a[1];norm=math.hypot(dx,dy)
        if norm>1:
            dx/=norm;dy/=norm;x,y=base_path[index]
            ld.polygon([(x+9*dx,y+9*dy),(x-6*dx-5*dy,y-6*dy+5*dx),(x-6*dx+5*dy,y-6*dy-5*dx)],fill='#ffffff')
    markers=[(base_path[0],'起','#087c72')]+([(base_path[-1],'终','#b84364')] if view.historical else [])
    for p,label,color in markers:
        x,y=p;ld.ellipse((x-18,y-18,x+18,y+18),fill=color,outline='white',width=2)
        ld.text((x-10,y-13),label,font=_font(20),fill='white')
    image.paste(layer,(0,120));draw=ImageDraw.Draw(image)
    draw.line((35,825,35+50*scale,825),fill='white',width=3)
    draw.text((35,790),'50 m',font=_font(16),fill='white')
    draw.text((1110,137),'北 ↑',font=_font(20),fill='white')
    note='© OpenStreetMap contributors · ODbL 1.0 · 离线矢量底图' if mapped else '无底图轨迹示意 · 不能据此确认地理位置'
    draw.text((30,870),note,font=_font(18),fill='#bed0e0')
    if view.historical:
        footer=view.timestamp+' 北京时间 · 原始留存轨迹'
    elif preview_ps and view.perturbation_m is not None:
        footer=f'配置预览（含 ±{view.perturbation_m:g} m 扰动示意），实际上传每次重新随机生成 · 未预测终点'
    else:
        footer='配置预览，非已完成运动 · 未预测终点'
    draw.text((30,903),footer,font=_font(18),fill='#bed0e0')
    output=io.BytesIO();image.save(output,'PNG');return output.getvalue()
