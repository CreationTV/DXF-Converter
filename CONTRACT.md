# 切图工坊 · 内部接口

Windows x64，Python 3.10，离线单文件 EXE。项目根目录下用 .venv\Scripts\python.exe -m pytest。运行依赖仅 numpy、opencv-contrib-python-headless、Pillow、标准库。测试另有 pytest、ezdxf。所有源码 UTF-8。

## Web 与服务端

* GET / 为 web/index.html，静态资源放 web/，用 /app.js /style.css 等根路径，均离线。POST /api/trace，Content-Type: application/json，JSON 为 {"image":"data:image/png;base64,...","params":{...}}。支持 PNG/JPEG/BMP/WebP/TIFF/GIF 首帧，透明合成白色，后端纠正 EXIF。返回 {"id":"随机字符串","width":1200,"height":800,"preview":"data:image/png;base64,...","paths":[...],"bounds":[minX,minY,maxX,maxY],"warnings":["..."]}。width、height 是工作图像像素，preview 是处理前原图等比例缩略图。坐标与工作图像同向（左上原点，Y 向下），bounds 为拟合后几何真实边界。服务端按 id 缓存最近若干结果。
* POST /api/export，JSON 为 {"id":"...","width":100.0,"height":60.0}，单位 mm，(0,100000]。返回二进制 DXF，文件名由前端设置。所有错误响应为 4xx 或 5xx 的 {"error":"中文原因"}，包括空图、id 失效。后端只在 127.0.0.1 随机端口启动，页面每 10 秒 POST /api/ping (JSON {}) 保活，长时间无活动自动退出。
* 参数 params（括号内为范围），前后端共用下列默认值。mode="centerline"（centerline 单线骨架 / outline 黑白闭合轮廓 / color 彩色色块边界），threshold=0（0 自动，1..254 整数），invert=false（亮线深底），denoise=12（0..5000 连通域最小面积 px²），gap=5（0..50 断线搭桥距离 px，0 关闭），prune=6（0..100 短毛刺长度 px，0 关闭），colors=5（2..16 整数，含背景），smooth=2（0..5 整数），tolerance=1.2（0.1..10 像素，越小越精细），arcs=true（圆弧拟合）。默认线稿。长边最大 3000px，过大等比采样并提示。参数像素单位为采样后的像素。

## Python

* tracing.py 提供 trace(rgb, params) -> (raw_paths, warnings)。rgb 是 numpy uint8 H×W×3 RGB，服务端已缩放，params 为上述 dict，warnings 为中文 str 列表。raw_paths 是 dict 列表，每项 {"points":[[x,y],...],"closed":bool,"layer":"CUT","color":"#1766ee"}，坐标为图像像素，闭合末点不重复首点。layer 使用简短 ASCII 大写字母数字下划线，如 CUT、COLOR_01 等，color 用于预览。只负责提取、连通和清理，smooth/tolerance/arcs 由下一步负责。
* geometry.py 提供 fit_paths(raw_paths, params) -> paths；get_bounds(paths) -> [minX,minY,maxX,maxY]；export_dxf(paths, width, height) -> bytes。paths 与 raw_paths 格式相同，但 points 为 [[x,y,bulge],...]，bulge 为当前点到下一点的圆弧凸度，0 为直线。图像坐标系下正值表示顺时针（SVG sweep=1），DXF 导出翻转 Y 并反转凸度符号。闭合路径最后一个点也有 bulge。须为普通 Python JSON 可序列化数值。导出以真实边框左下为 (0,0)，等比例保留圆弧，非等比对弧精细离散，校正极值确保 DXF 实际边界精确等于指定宽高。单一水平或竖直线（某维为零）前端该维显示 0 且禁用，允许传 0，后端对应尺寸保持 0。所有路径退化为点时应报错。
* app.py 提供 make_server(port=0) 返回具备 serve_forever() 的 HTTPServer 实例，主入口启动并打开浏览器。开发和打包测试可 --no-browser --port 具体端口。
