# 刺绣底稿拼稿（Embroidery Draft Stitcher）

把刺绣底稿的分张 PNG 扫描件拼回整幅。上传**同向、同尺度**的 PNG，在页与页
重叠区域成对标记对应点并填写像素容差，系统以**首图为基准**，给每页求整数像素
平移，渲染并提供整幅 PNG 下载。

## 运行

### Docker Compose（推荐）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

容器用 gunicorn 单 worker + 多线程运行（状态在内存中，必须单 worker，
否则多进程状态不共享）。

### 本地开发

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python run.py          # http://localhost:8000
```

## 使用流程

1. **上传**：一次选多张 PNG（首张为基准页，其平移恒为 (0,0)）。
2. **标点**：在两张页的画布上各点一下同一物理位置，填容差（像素），提交点对。
   横、纵偏差分别独立判定。
3. **查看可行平移范围**：每个已连到首图的页给出整数区间
   `dx ∈ [dx_min, dx_max]`、`dy ∈ [dy_min, dy_max]`。
4. **固定页**：在可行区间内给某页指定整数 (dx, dy) 重拼；其余已固定页保持原位。
5. **下载**：在结果区下载整幅 `montage.png`（透明背景，按上传顺序叠加）。
6. 连不到首图（没有任何点对/固定路径相连）的页标记为**待拼**，不进入拼稿。

## 约束模型

设页 i 的平移为 `(dx_i, dy_i)`，首图 `dx_0 = dy_0 = 0`。页 i 上点 `(ax,ay)`
与页 j 上点 `(bx,by)` 是同一物理点，容差 t，则：

```
dx_j - dx_i = ax - bx ，偏差不超过 t
dy_j - dy_i = ay - by ，偏差不超过 t
```

每个点对展开为 4 条**差分约束**（`v - u <= w`），固定页用相对常量节点
`x0=0` 的上下界表示。用 Floyd–Warshall 求全源最短路：

- 出现负环 ⇒ 约束无解；
- 否则对从 x0 可达的每个变量，`-dist[i][x0] <= v_i <= dist[x0][i]`
  即该页可行整数平移范围；
- 从 x0 不可达的页无法连到首图 ⇒ 待拼。

拼稿默认取各页可行区间的**下界**作为实际平移（固定页取固定值）。

## 无解退回

每次改约束（补点、删点、固定、取消固定）前先快照点对与固定状态，再重解：

- **可行** ⇒ 接受新状态，渲染新拼稿，记为"上次可用"；
- **无解** ⇒ 整体回滚到快照，接口返回 409，**保留上次拼稿 PNG 和所有固定
  位置不变**，前端红条提示原因。

## 目录结构

```
app/
  __init__.py      Flask 路由与 JSON API
  solver.py        差分约束（Floyd–Warshall）求解器
  store.py         内存状态、快照/回滚、重解与重渲染
  render.py        整数平移合成 PNG
  static/          拼稿页（index.html + app.js）
tests/test_app.py  求解器、状态退回、HTTP 全流程单测（16 项）
run.py             本地开发入口
Dockerfile / docker-compose.yml / requirements.txt
```

## 测试

```bash
python -m unittest discover -s tests -v
```

端到端实测脚本（需先启动服务）覆盖跨页链式约束、可行区间、待拼、
冲突点对 409 退回且拼稿字节不变、固定/重固定/退回等，见报告。

## 已知边界

- 状态存内存，重启进程即清空；仅支持单 gunicorn worker。
- Floyd–Warshall 为 O(n³)，页量在数十页量级足够；超大项目需换增量求解。
- 仅做平移（题目假设同向、同尺度），不含旋转/缩放校正。
