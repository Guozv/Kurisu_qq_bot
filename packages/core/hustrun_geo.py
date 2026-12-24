"""Explicit WGS84/GCJ-02 conversion for campus map display (lat, lon order)."""
import math


def wgs_to_gcj(lat, lon):
    if not (72.004 <= lon <= 137.8347 and .8293 <= lat <= 55.8271):
        return lat, lon
    x, y = lon - 105, lat - 35
    a = -100 + 2*x + 3*y + .2*y*y + .1*x*y + .2*math.sqrt(abs(x))
    b = 300 + x + 2*y + .1*x*x + .1*x*y + .1*math.sqrt(abs(x))
    a += (20*math.sin(6*x*math.pi) + 20*math.sin(2*x*math.pi))*2/3
    a += (20*math.sin(y*math.pi) + 40*math.sin(y*math.pi/3))*2/3
    a += (160*math.sin(y*math.pi/12) + 320*math.sin(y*math.pi/30))*2/3
    b += (20*math.sin(6*x*math.pi) + 20*math.sin(2*x*math.pi))*2/3
    b += (20*math.sin(x*math.pi) + 40*math.sin(x*math.pi/3))*2/3
    b += (150*math.sin(x*math.pi/12) + 300*math.sin(x*math.pi/30))*2/3
    rad = math.radians(lat)
    magic = 1 - .006693421622965943 * math.sin(rad)**2
    a = a*180 / ((6378245*(1-.006693421622965943))/(magic*math.sqrt(magic))*math.pi)
    b = b*180 / (6378245/math.sqrt(magic)*math.cos(rad)*math.pi)
    return lat+a, lon+b


def gcj_to_wgs(lat, lon):
    a, b = lat, lon
    for _ in range(5):
        aa, bb = wgs_to_gcj(a, b)
        a -= aa-lat
        b -= bb-lon
    return a, b


def xy(point, origin=(30.51494, 114.40096)):
    lat, lon = point
    return ((lon-origin[1])*111320*math.cos(math.radians(origin[0])), (lat-origin[0])*111320)


def latlon(point, origin=(30.51494, 114.40096)):
    x, y = point
    return origin[0]+y/111320, origin[1]+x/(111320*math.cos(math.radians(origin[0])))


def length(points):
    return sum(math.dist(xy(a), xy(b)) for a,b in zip(points,points[1:]))


def inside(point, ring):
    x,y=point
    result=False
    for (ax,ay),(bx,by) in zip(ring,ring[1:]):
        if (ay>y)!=(by>y) and x < (bx-ax)*(y-ay)/(by-ay)+ax:
            result=not result
    return result
