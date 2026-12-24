# 西操路线地图数据

底图和跑道边界来自 © OpenStreetMap contributors，采用 ODbL 1.0：
https://www.openstreetmap.org/copyright

西操跑道：relation 13706666，内圈 way 1023639997，外圈 way 1023639998。
https://www.openstreetmap.org/relation/13706666

west_map.json 是公开地图数据的裁剪版（不包含 OSM 编辑者资料）。地图坐标为 WGS84。
route_hand.json 是沿内圈向外约 3 米描线、约每 2 米采样的西操路线，保存为 GCJ-02（纬度、经度顺序），用于与应用高德地图坐标一致。形状由跑道边界决定，不使用椭圆拟合。
当前预览应用与执行端相同的三次平滑，显示时从 GCJ-02 转回 WGS84，与本地矢量底图叠加。

旧留存文件没有声明坐标系；显示沿用应用的 GCJ-02 约定，不修改原坐标。没有学校原始 GPS 数据时，不能据此证明旧记录的测量坐标系。

离线图片标注 OpenStreetMap 来源；超出地图范围或底图不可用时明确显示“无底图轨迹示意”。图片不表示真实运动发生或学校已审核有效。

重建：python -m scripts.calibrate_west_route。仅访问公开地图；不会访问学校接口或提交记录。地图更新后需重新进行跑道包含性测试及人工叠图核验。
