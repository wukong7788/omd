# us-sync-tool 在 OpenWrt 上的部署

任务使用 OMD 的公开 yfinance 和 XNYS 日历 API，支持以下两个独立数据集（每个数据集对应独立 R2 前缀与 OpenWrt 任务目录）：

1. **`r10a0`（默认，`schema_version=1`，前缀 `omd/yfinance/r10a0`）**：取自 FunMoney Backtest 的 `config/universe/us_r10.yaml`，共 13 只 ETF，统一起始日 `2018-01-03`：
   `SPY QQQ IWM XLK XLF XLE XLV SMH USMV TLT GLD SHY IEF`
2. **`us_dual`（`OMD_DATASET=us_dual`，`schema_version=2`，前缀 `omd/yfinance/us_dual`）**：支持美股双策略（Sub1 R12 + Sub3），共 16 只 ETF（在 `r10a0` 基础上增加 `DBMF`、`PDBC`、`BIL`）。其中 `DBMF` 有效起始日为上市日 `2019-05-08`，其余 15 只为 `2018-01-03`。`daily_bars.parquet` 不为 `DBMF` 生成上市前 NaN 占位行，并在 manifest 中记录 `symbol_start_dates` 与 `symbol_rows`（允许 `DBMF` 在 2019–2020 年间合法的零成交量交易日）。

每次有新的就绪交易日时，从 `2018-01-03` 全量拉取到该交易日。采用美东
`18:00` 就绪线和实际交易日历，允许次日补发。OHLCV 沿用 OMD 的
`RAW_WITH_ADJ_CLOSE` 口径，保留单独的 `adj_close` 和稀疏的公司行动表。
发布要求各标的覆盖自各自有效起始日至最新交易日的全部预期 XNYS 交易日，且调整收盘价有效。
每天重取全历史可以纳入源端历史修订。各发布版本保留实际抓取时间，
适合表示抓取时的历史视图，原交易日的历史可见性需要另有证据。

## 安装

准备一台已启用 Docker 的 64 位 OpenWrt（`x86_64` 或 `aarch64`），
将 Docker 数据目录和任务状态放在持久磁盘。容器需要访问 Yahoo Finance、
R2 和 `open.feishu.cn`。以下的 `/mnt/data` 代表该磁盘的挂载位置。
每个 R2 前缀安排一个生产任务。

1. 在 Cloudflare 创建私有 R2 桶和限定到该桶的 Object Read & Write 凭据。
   在飞书群创建自定义机器人，建议启用签名。若启用关键词校验，可设置 `OMD`（兼容 `OMD R10A0` 与 `OMD US_DUAL`）。
2. 从 OMD 仓库根目录构建镜像。可在一台 Docker 构建机上针对路由器架构构建，
   再用 `docker save` 和 `docker load` 转移镜像。

   ```sh
   # ARM64 路由器改用 linux/arm64
   docker buildx build --platform linux/amd64 --load \
     -f deploy/r10a0/Dockerfile -t us-sync-tool:local .
   ```

3. 将 `run-openwrt.sh` 和 `.env.example` 拷贝到路由器的任务目录。下面的命令
   在 OpenWrt 上执行。将占位值替换为实际配置，飞书未启用签名时将
   `FEISHU_SECRET` 留空。

   ```sh
   cd /mnt/data/us-sync-tool
   mkdir -p state
   chown 65532:65532 state
   chmod 700 state
   (umask 077; cp .env.example .env)
   vi .env
   sh ./run-openwrt.sh /mnt/data/us-sync-tool
   ```

   `.env` 留在路由器上。镜像从仓库的锁文件安装运行依赖，构建上下文只包含
   源码和构建所需的项目文件。OpenWrt 通过 `--env-file` 将凭据注入任务。

4. 首次成功后，用路由器的 `crontab -e` 加入以下任务。路由器使用北京时间时，
   美东 `18:00` 就绪线对应北京时间次日 `06:00`（夏令时）/ `07:00`（冬令时）。
   建议将 `r10a0` 与 `us_dual` 错峰调度在 `09:15–10:50`（确保在下游 `11:20` 首次拉取前完成上线，且含多次补跑窗口）。
   当前批次已经发布且飞书已确认时，补跑只核对 R2 指针，不再拉取 Yahoo 或发卡片。用
   `logread -e us-sync-tool` 查看记录。

   ```cron
   15 9,10 * * 2-6 sh /mnt/data/us-sync-tool/run-openwrt.sh /mnt/data/us-sync-tool 2>&1 | logger -t us-sync-tool
   45 10 * * 2-6 sh /mnt/data/us-sync-tool/run-openwrt.sh /mnt/data/us-sync-tool 2>&1 | logger -t us-sync-tool
   20 9,10 * * 2-6 sh /mnt/data/us-dual-sync-tool/run-openwrt.sh /mnt/data/us-dual-sync-tool 2>&1 | logger -t us-dual-sync-tool
   50 10 * * 2-6 sh /mnt/data/us-dual-sync-tool/run-openwrt.sh /mnt/data/us-dual-sync-tool 2>&1 | logger -t us-dual-sync-tool
   ```

   其中 `/mnt/data/us-dual-sync-tool/.env` 可参考 `deploy/r10a0/.env.us_dual.example`（设置 `OMD_DATASET=us_dual` 与 `R2_PREFIX=omd/yfinance/us_dual`），两套目录互相隔离、严禁共用同一 `R2_PREFIX` 或 `state/`。

## R2 对象和故障恢复

```text
omd/yfinance/r10a0/
  latest.json
  commits/<交易日>-<随机ID>.json
  releases/<交易日>-<随机ID>/
    manifest.json
    daily_bars.parquet
    corporate_actions.parquet
    analyst_estimates.parquet  # 配置股票后生成
```

`latest.json` 与该版本的 `manifest.json` 内容一致，提供 `release_path`、
源参数、抓取时间及每个 Parquet 的字节数、SHA-256 和行数。行情与行动日期列为
Parquet DATE。发布前逐个 ETF 检查 Yahoo 的分红和拆股字段及其有效性。
公司行动可能包含 `dividend`、`split` 和 `capital_gain`。字段齐全且无事件时，
仍写入带固定 schema 的空表。

上传先写版本目录，再从 R2 下载比对各文件。全部匹配后写入不可变的
`commits/<版本>.json`，再更新 `latest.json`。中途失败时，之前的指针仍然可用。
缺少提交记录的版本保留供排查。
下次执行会重新尝试。消费者可先读 `latest.json`，再按 `release_path` 拉取并校验。
此输出采用 OMD 日线和行动表结构，接入 FunMoney 的行情与质量文件需要适配。

启用生产端通知时，R2 更新成功后发送飞书卡片。卡片包含美东交易日、覆盖和版本信息。
`run-openwrt.sh` 在同步进程非零退出时也会发送异常卡片，标明 OpenWrt 阶段和退出码。
异常卡片由 OpenWrt 宿主机的 `curl`、`ucode` 和 `jsonfilter` 发送，签名机器人还需
`ucode` 的 `digest` 模块。宿主机发送异常卡片后保留原始任务退出码。
已确认的通知记录在持久状态目录。
失败时下次尝试通知当前版本。若飞书收到消息但响应丢失，重试可能收到重复通知，
可用消息内的版本 ID 辨识。

由 Windows 负责完成通知时，在生产端配置 `FEISHU_NOTIFY_ENABLED=0`，
这会同时关闭容器内的成功卡片和 OpenWrt 宿主机 `run-openwrt.sh` 的异常卡片。
OpenWrt 仍校验并发布 R2 版本，Windows 可在完成本地清洗和 QC 后发送卡片。

## 分析师一致预期与 PIT

在 OpenWrt 的 `.env` 设置 `R10A0_ANALYST_SYMBOLS=AAPL,MSFT`，用自己的股票清单
替换示例。留空时只发布 ETF 行情。R10A0 的 ETF 没有该股票一致预期数据。
股票配置从下一个发布版本生效，过去的观测保留各自的实际采集范围。

由 OMD 获取 Yahoo EPS 和营收的 `avg`，保留当季、下季、当财年、下财年
四个相对标签（`0q`、`+1q`、`0y`、`+1y`）。每只请求股票保留一行、
UTC `observed_at`、各接口状态和缺失值。个别无数据、失败或非股票的行可用于
审计覆盖。Yahoo 请求异常由 OMD 分类，暂时性失败按 OMD 的策略重试。
yfinance 1.8.0 会将首个可用预期币种填到所有期间，所以发布文件的逐期币种列
保留为空。EPS 会计方法采用 Yahoo 的默认口径标签。另保存 Yahoo 的公司财务货币
作为参考。相对标签需要另有
财年期末证据才能跨观测识别同一个财务期间。

研究端使用 R2 **不可变提交对象的服务器 LastModified** 判断每个快照何时可用。
例如，配置只读 remote 后列出提交和服务器时间。

```sh
rclone lsjson r2:example-private-bucket/omd/yfinance/r10a0/commits \
  --files-only --use-server-modtime
```

下载提交 JSON，再按其 SHA-256 校验一致预期文件。将对应提交对象的服务器时间
保留到本地研究索引。保守可用时间取
`max(observed_at, commit.LastModified + 1 second)`，一秒缓冲覆盖 R2
时间的秒级精度。只有可用时间小于等于策略决策时间的行才能进入 as-of 查询。
没有提交时间或校验失败的观测不可用。`through_session` 只是随批行情的交易日。
采集前的历史预期仍然缺失。

[rclone S3 服务器时间说明](https://rclone.org/s3/#avoiding-head-requests-to-read-modification-time)

---

## Massive 并行方案（方案 A：存量底表 + $0 档增量，无需 R2 中转）

用于与现有 `yfinance` 任务在同一台 OpenWrt Docker 上**并行运行观察**，默认将结果原子发布到本地挂载目录 `/output`（`PUBLISH_MODE=local`），无需经 Cloudflare R2 中转；后续迁至服务器时可直接沿用同一容器与入口。

### 1. 构建镜像（与老方案共用同一镜像）

```sh
docker buildx build --platform linux/amd64 --load \
  -f deploy/r10a0/Dockerfile -t us-sync-tool:local .
```

### 2. 初始化 OpenWrt 任务目录

将 `deploy/r10a0/run-openwrt-massive.sh` 和 `deploy/r10a0/.env.massive.example` 拷贝到路由器独立目录（例如 `/mnt/data/us-dual-massive-sync`），并放入一次性的存量历史底表（来自现有 `us_dual` 最新快照的 `daily_bars.parquet` 与 `corporate_actions.parquet`）：

```sh
cd /mnt/data/us-dual-massive-sync
mkdir -p state output baseline
chown 65532:65532 state output
chmod 700 state
chmod 755 output baseline
# 将现有 us_dual 的 daily_bars.parquet 与 corporate_actions.parquet 放入 ./baseline/
(umask 077; cp .env.massive.example .env)
vi .env   # 填入 MASSIVE_API_KEY 与飞书配置
sh ./run-openwrt-massive.sh /mnt/data/us-dual-massive-sync
```

### 3. 并行 Cron 调度（与老方案错峰，避开 `:00` / `:30` 飞书高峰）

Massive $0 档限速 `5 req/min`，16 只 ETF 增量窗口（默认重叠 30 天）单次约 3 分钟；建议排在老 `yfinance` 任务后错峰 5～15 分钟运行，且**不要安排在整点 `:00` 或半点 `:30`**（避免飞书通知丢失/限流）：

```cron
37 9,10 * * 2-6 sh /mnt/data/us-dual-massive-sync/run-openwrt-massive.sh /mnt/data/us-dual-massive-sync 2>&1 | logger -t us-dual-massive
55 10 * * 2-6 sh /mnt/data/us-dual-massive-sync/run-openwrt-massive.sh /mnt/data/us-dual-massive-sync 2>&1 | logger -t us-dual-massive
```

### 4. 核心参数与门禁说明

- `PUBLISH_MODE=local`（默认）：原子写入 `/output/{latest.json, commits/, releases/}`，不依赖 R2；若并行期间也想上传至独立 R2 测试前缀，可改为 `PUBLISH_MODE=r2` 并补充 `R2_*` 配置（注意严禁与老方案共用同一 `R2_PREFIX`）。
- `MASSIVE_RPM=5`（默认）：启用 $0 档滑动窗口限速；升级付费档后可设为 `none`。
- `MASSIVE_OVERLAP_DAYS=30` / `MASSIVE_OVERLAP_MAX_REL_DIFF=0.005`：每次向后重叠校验 30 天（若基线之后发生新拆股会自动先对底表做拆股缩放，再校验重叠区收盘价偏差 `<= 0.5%`），全曲线从最新交易日向后重算 `adj_close`，并将成交量显式 `round` 为 `int64` 对齐 `BAR_SCHEMA`。
