# 地震预警 → iPhone（Bark）推送

在 NAS（无公网 IP 也能跑）上抓取国内地震预警/速报信息，秒级推送到 iPhone，用 Bark 接收。

> **核心结论**：Bark 推送是 **NAS 出站请求 → 苹果 APNs → 手机**，手机收推送不经过你的服务器。
> 所以**没有公网 IP 完全不影响推送**；唯一需要"手机能连上服务器"的场景是 Bark App 首次注册 device_token，
> 那一次在局域网里（或回家时）完成即可。详见 [`docs/方案设计.md`](docs/方案设计.md)。

**当前状态：配置已填好（Bark key 已实测可用 + 自动定位），可直接部署。**

---

## 快速开始

### 0. 前置：让 iPhone 能收推送（5 分钟）

1. App Store 安装 **Bark**
2. 用官方服务器：打开 App 就有一串 key（形如 `wFo.p3wCmHDi`）
3. **iOS 设置 → 通知 → Bark → 允许通知 + 打开「关键警报」**（不开这一步，半夜静音收不到预警）
4. 自测：`curl "https://api.day.app/你的KEY/测试/推送成功"`

### 1. 配置

```bash
cp watcher/config.example.yaml watcher/config.yaml
```

至少改两处：`location`（坐标，或开 `auto_from_ip`）和 `bark.servers[].device_keys`。

```yaml
location:
  name: "家"
  lat: 0.0
  lon: 0.0
  auto_from_ip: true      # 留 0 则由出口 IP 自动定位（城市级 ±10~50km）
bark:
  servers:
    - name: official
      enabled: true
      base_url: "https://api.day.app"
      device_keys: ["你的BarkKey"]
```

### 2. 本地冒烟测试（不启动容器）

```bash
cd watcher
pip install -r requirements.txt

python main.py --test            # 发一条模拟预警(critical)，验证手机能否被震醒
python main.py --dry-run         # 只打印判定逻辑，不推送，用来校阈值
```

### 3. 启动（有 SSH）

```bash
docker compose up -d eq-watcher
docker compose logs -f eq-watcher
```

日志里应出现：

```
WARNING eq  已按出口 IP 定位：<你的城市> (xx.xxxx, xxx.xxxx)，来源 wolfx
INFO    eq  监控位置 家 (xx.xxxx, xxx.xxxx)，启用数据源 3 个
INFO    eq  首次启动：建立基线（只记录、不推送）
```

> 首次启动会**只建基线不推送**，避免把最近 50 条历史地震糊你一脸。

### 4. 可选：自建 Bark Server（更私密、无限量）

```bash
mkdir -p data/bark
docker compose --profile selfhost up -d bark-server
curl http://<NAS内网IP>:8080/ping     # 返回 pong 即成功
```

**在 Bark App 里添加私有服务器**：手机连家里 Wi-Fi → 服务器地址填 `http://<NAS内网IP>:8080` → 拿到新 key → 填回 `config.yaml` 的 `selfhost` 段（并设为 `enabled: true`）。

出门在外照样能收推送；只有换手机/重装 App 时才需要再连一次家里网络。

### 5. 可选：Cloudflare Tunnel（随时随地可注册，长期最优）

```bash
cp .env.example .env      # 填入 Cloudflare 隧道 token
docker compose --profile selfhost --profile tunnel up -d
```

Cloudflare Zero Trust → Networks → Tunnels 里把 `bark.你的域名` 指向 `http://bark-server:8080`，
然后 Bark App 服务器地址填 `https://bark.你的域名`。自带 HTTPS 证书，体验最好。

**没有域名？** 用 Tailscale：NAS 和 iPhone 都装 Tailscale，App 里填 `http://100.x.x.x:8080` 注册，注册完把手机上的 Tailscale 关掉即可。

---

## 在 NAS 上怎么启动

- **极空间用户直接看 [`docs/极空间部署指南.md`](docs/极空间部署指南.md)**（图形界面全程无命令行，含「创建项目」对话框逐项填法）
- 群晖 / 威联通 / 有 SSH 的机器看下面：

**思路：在电脑上把配置改好 → 把 `watcher` 目录丢上 NAS → 用 Docker 的 Compose/项目 功能拉起。**

### 第 1 步：电脑上改好配置（别在 NAS 上编辑）
改 `watcher/config.yaml` 里的坐标和 Bark key。

### 第 2 步：目录传到 NAS
只需上传 **`watcher` 这一个目录**（7 个文件），其它文件不用上 NAS：
```
docker/eq-bark-push/watcher/
├── main.py  sources.py  bark.py  geo.py  store.py  requirements.txt  config.yaml
```

### 第 3 步：起容器（三选一）

| 场景 | 命令 / 操作 |
|---|---|
| 群晖 Container Manager「项目」、极空间 Docker 的 Compose | 新建项目 → 粘贴 `docker-compose.nobuild.yml` → 部署 |
| 面板只能拉镜像、不支持 build | 用 `docker compose -f docker-compose.nobuild.yml up -d` |
| 有 SSH 且支持 build | `cd /path/to/eq-bark-push && docker compose up -d eq-watcher` |

> 图形面板没有 Compose 入口时，用「添加容器」：镜像 `python:3.12-slim`，
> 挂载 `watcher目录 → /app`，工作目录 `/app`，环境变量 `TZ=Asia/Shanghai`、`CONFIG=/app/config.yaml`、`STATE=/app/data/state.db`，
> 命令 `sh -lc "pip install --no-cache-dir -q -r requirements.txt && exec python main.py"`，重启策略选"总是"。

### 第 4 步：确认起来了
```bash
docker logs -f eq-watcher
```

### 第 5 步：接上手机（决定能不能把你震醒）
1. 用 `python main.py --test` 或 `curl` 先验证能收到
2. **iOS 设置 → 通知 → Bark → 打开「关键警报」**（不开则半夜静音收不到）
3. 关闭低电量模式，允许 Bark 后台刷新

---

## 配置说明（`watcher/config.yaml`）

| 配置项 | 说明 |
|---|---|
| `locations` | 监控位置列表，可多个；每项可单独设 `radius_km` 和 `min_intensity` 覆盖全局阈值。建议直接在网页里改 |
| `location` | 兜底单点：仅当 `locations` 为空时生效，`auto_from_ip: true` 可按出口 IP 定位 |
| `web` | 网页界面的开关/**容器内端口**（默认 8090）与口令；对外端口由 compose 的 `ports` 左边决定 |
| `filter.min_magnitude` | 速报类最低推送震级（默认 3.5） |
| `filter.max_distance_km` | 震中距阈值（默认 300km） |
| `filter.min_local_intensity` | 估算烈度阈值（默认 2.5 度，低于则不推） |
| `priority.critical_*` | 满足条件时用 `critical` 级别硬闯勿扰/静音 |
| `bark.servers` | 推送通道：`base_url` + `device_keys`（多个 key 用逗号分隔）。建议在网页里改；多通道互为冗余，任一成功即算送达 |
| `heartbeat` | `interval_hours` 心跳周期（默认 168=每周）；`all_down` 全源故障告警；可填 Healthchecks.io 地址做 NAS 整机存活监控 |
| `sources.*` | 数据源开关与轮询间隔；**不要**把间隔调到 5 秒以下 |

## 网页配置界面

启动后打开 **`http://NAS内网IP:18090`**（容器内部监听 8090，由 compose 映射到宿主端口；
如果用的是 `docker-compose.yml` / `docker-compose.nobuild.yml`，默认是 `http://NAS_IP:8090`），可以在浏览器里：

- **配置 Bark 推送地址与 key**：默认 `https://api.day.app`，可改成自建 bark-server 的地址；支持多个通道、每个通道多个 key（冗余）
- **增删改监控位置**（名称/纬度/经度/每个位置自己的半径与烈度门槛），支持多个位置
- **用出口 IP 定位**一键生成一个位置（城市级精度，之后可改成精确坐标）
- **调心跳频率**（每周 / 每天 / 关闭 / 自定义小时）
- **调全源故障告警**（连续多久抓不到数据才提醒、重复间隔）
- 看各数据源的成功率和最近成功时间
- 点「发一条测试推送」立刻验证手机能否收到

保存后**立即生效**（位置、阈值、Bark 通道热重载，不用重启容器），写回 `config.yaml` 时会**保留原有注释**（用 ruamel.yaml 做往返编辑），首次保存会留一份 `config.yaml.bak`。

> ⚠️ 这个页面默认**没有密码**，只适合在家里局域网用。**不要把这个端口映射到公网**。
> 如果想加一道门槛，在 `config.yaml` 里设 `web.token: "一串随机字符"`，之后访问要带 `?token=...`。

## 通知频率

| 消息 | 默认频率 | 说明 |
|---|---|---|
| 地震预警 / 速报 | 触发即推 | 按位置判定，近处强预警走 `critical` 硬闯静音 |
| 「✅ 服务正常」心跳 | **每周一次** | 证明服务还活着；嫌吵可以在网页里关掉 |
| 「⚠️ 地震监控已失效」 | **所有数据源都抓不到时才推** | 默认连续 15 分钟无一次成功才告警，故障持续时最多每 6 小时提醒一次；恢复后补一条「已恢复」 |
| 单个数据源失败 | **不推送**，只写日志 | 非官方源偶发抽风是常态，不值得打扰（想看就设 `heartbeat.single_source_alert: true`） |

## 推送长什么样

```
🚨 地震预警 M9.9              ← 标题：类型 + 震级
千島列島 距2738km             ← 震中位置 + 距离
预计到达时间 13:58:34          ← S 波（破坏性震动）到达时刻
预计震感不明显。                ← 按预估烈度变措辞
来源: JMA 第17报               ← 信息源 + 报次
震源: 48.20, 153.40 深度140km
距离: 震中2738km 震源2742km
预计: P波+426秒 S波+752秒 烈度0.0
震级: M9.9 最大烈度7
发震: 2026-10-16 13:45:32
```

排序不是为了好看——iOS 锁屏折起来只显示「标题 + 正文首行」，
所以**前三行必须是"在哪、什么时候到、怎么办"**，后面的技术细节被截断也不影响决策。

近处预警的样子（会更紧迫）：

```
🚨 地震预警 M5.0
辽宁大连市金州区 距19km
预计到达时间 13:48:30
可能有明显震感。请保持冷静，远离窗户和悬挂物。
来源: 成都减灾所 ICL 第1报
...
```

来源短名：`成都减灾所 ICL` / `国家台网 CENC` / `四川地震局` / `国家台网·正式测定` / `USGS`。
想改文案或改措辞档位，改 `watcher/main.py` 里的 `compose_message()` / `advice_for()` 两个函数；
波速和烈度公式在 `watcher/geo.py`。用 `python selftest.py` 可以预览各种场景的文案，不用等真实地震。

**配了多个监控位置时**，首行会写明是哪个位置最近，末尾追加其他命中的位置：

```
🚨 地震预警 M5.0
辽宁大连市金州区 距公司 15km          ← 取命中位置里烈度最高的那个
...
发震: 2026-11-30 23:36:54
其他位置: 家 距19km 烈度4.0
```

只配一个位置时格式不变（`距19km`），所以你现有的通知样式不会被破坏。

## 数据源

| 源 | 类型 | 延迟 | 覆盖 | 备注 |
|---|---|---|---|---|
| `icl` | 预警 | 秒级 | 全国 | 成都高新减灾研究所，带震中烈度，**主力** |
| `wolfx_cenc_eew` | 预警 | 秒级 | 全国 | Wolfx 聚合，与 ICL 互备 |
| `wolfx_sc_eew` / `fj_eew` / `cq_eew` | 预警 | 秒级 | 省域 | 按需开 |
| `wolfx_cenc_eqlist` | 速报 | 分钟级 | 全球 | CENC 正式测定目录 |
| `usgs` | 速报 | 分钟级 | 全球 | 兜底 |

⚠️ 全部为非官方接口，注意频率（≥5 秒/次）、不要商用、单源随时可能变更 → **务必多源冗余**。
（顺带一提：中国地震台网官网 `ceic.ac.cn/ajax/speedsearch` 改版后已 404，网上老教程全部失效。）

## 目录结构

```
eq-bark-push/
├── docker-compose.yml          三服务：watcher / bark-server / cloudflared（后两个可选）
├── docker-compose.nobuild.yml  免构建版 —— 极空间等不支持 build 的 NAS 用这个
├── .env.example                仅 Cloudflare Tunnel 需要
├── selftest.py                 本地自检（真实抓取 + 判定逻辑）
├── docs/方案设计.md            完整方案：原理、选型对比、坑、合规
├── docs/极空间部署指南.md       极空间图形化部署全流程
└── watcher/
    ├── config.example.yaml     配置样例
    ├── main.py                 调度 / 多位置判定 / 去重 / 分级 / 告警
    ├── webui.py                网页配置界面（标准库实现，零额外依赖）
    ├── sources.py              数据源适配器（加源只改这里）
    ├── bark.py                 Bark 推送（多服务器多设备 + 重试）
    ├── geo.py                  距离 / 烈度粗估 / S 波到达
    ├── store.py                sqlite 幂等状态
    └── Dockerfile
```

## 交付验证情况

| 项目 | 状态 |
|---|---|
| 各数据源真实抓取（ICL / Wolfx EEW / Wolfx 目录 / USGS） | ✅ 已实测 |
| Bark key 实测（active + critical 两次 POST） | ✅ `code:200 success` |
| `python main.py --test` 端到端推送 | ✅ 推送成功 |
| 判定、分级(critical)、文案、幂等去重 | ✅ `python selftest.py` 全绿 |
| 多源独立线程轮询（慢源不阻塞快源） | ✅ 已实测 |
| 出口 IP 自动定位 | ✅ Wolfx GeoIP → ip-api 双源降级 |
| `docker compose config`（默认 + selfhost + tunnel + nobuild） | ✅ 校验通过 |
| 镜像构建与容器运行 | ⚠️ 本机 Docker 守护进程未运行，未执行；请在 NAS 上验证 |

> 实测提示：`api.wolfx.jp` 响应 1~15s 且偶发超时，`mobile-new.chinaeew.cn` 偶发 SSL 中断——
> 这属于非官方接口的常态，已用「重试 + 宽松超时 + 多源冗余」覆盖。

## 排查

| 现象 | 处理 |
|---|---|
| `--test` 成功但真实预警收不到 | 检查 `filter` 阈值是否过严；看日志的 `原因=...` |
| 手机静音时不响 | iOS 通知里给 Bark 开「关键警报」权限，并确认用的是 `critical` 级别 |
| 半夜收不到 | 关低电量模式；勿扰/专注模式允许 Bark |
| 同一次地震响多次 | 确认 `filter.dedupe_cross_source: true` |
| 某源一直失败 | 正常现象（非官方源会抽风）。**Wolfx 服务器在日本，国内访问 1~15s 波动，超时属常态**。已改为每个源独立线程，不会拖累主力源 ICL |
| 日志里全是 `抓取失败`，看着像崩了 | 那是只记录失败、不记录成功造成的错觉。看每隔 5 分钟的那行 `近 5 分钟：成功 N / 失败 M` 才是真实健康度 |
| Wolfx 大量 `Read timed out` | 主因是 **UA 被 Cloudflare 当爬虫挂起**（`api.wolfx.jp` 在 Cloudflare 后面）。已改用浏览器 UA，实测成功率从 2/5 提到 4/5。若仍偏高，说明是该源本身不稳，考虑关掉 |
| 定位到你没去过的城市 | IP 定位被 ISP 出口带偏，手填 `location.lat/lon`，或删 `data/state.db` 重新定位 |
| 想接测试事件 | 直接 `python main.py --test` |

## 免责

数据源均为非官方/未授权接口，本方案仅适合**个人自用**。信息延迟远大于正规预警系统，
**不可替代官方预警渠道**；单机 NAS 存在断电断网风险，别当唯一保命手段。
