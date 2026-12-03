> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 干线甩挂运价推荐特征服务（`freight_lane_features`）

面向公路零担线路运力策略师的线上特征版本兼容、超时冷启兜底与可复核报价精排后端工程。系统仅使用 Python 3.11 标准库运行，零第三方依赖，支持 `v1`/`v2` 双版本在线特征契约平滑演进、上游延迟因果先验回退、动态 Padding 批不变性特征拼接、温度缩放置信度校准与 OOD 拒识、契约换版影响裁定与一次性紧急回滚，以及 SQLite WAL 血缘审计台账。

## 架构与模块划分

核心流水线由 8 个物理隔离且严格遵循有向无环图（DAG）的子包构成：

1. `lane_request_schema`：车货匹配请求解析、混用 `Z` 与 `+08:00` 时区统一 UTC 分桶、吨/公斤与公里/米单位归一化以及脏单隔离。
2. `feature_contract_reg`：SQLite WAL 双版本在线特征契约注册表，支持字段改名、类型放宽校验与迁移视图生成，以及激活兼容性门控、契约撤下、带幂等令牌的紧急回滚与事件流水。
3. `dual_schema_migrator`：兼容 `v1`/`v2` 的在线特征迁移转换器，内置变换图环检测与基于「代码版本 + 配置哈希 + 契约摘要 + 上游摘要」的缓存失效键。
4. `staleness_fallback`：上游特征超时与过期降级引擎，严格按事件时间 `< 查询时刻` 的因果历史窗计算分级先验，杜绝未来数据穿越。
5. `tariff_feature_join`：线路甩挂运价卡与车队实时/序列特征拼接，使用动态 Padding 与逐层有效掩码池化并锁定静态统计量，保证 `batch=1` 与混长短拼批输出一致。
6. `carrier_linear_ranker`：线性加权报价精排、温度缩放校准（降低 ECE）、基于 Z 距离/能量/价带的 OOD 拒识，以及空候选与全负样本桶安全评估。
7. `feature_lineage_log`：绑定特征契约版本、配置哈希、降级原因与批次发单裁定的 SQLite WAL 血缘审计台账与原子 JSON 导出。
8. `contract_dispatch_guard`：批次开工钉选唯一仍适用的已登记契约，批次结束按换版影响（兼容演进/撤下/不兼容回滚）裁定整批报价放行或拦截，同批报价只共用一份契约摘要。

## 快速运行

### 1. 运行完整单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. CLI 运行正常与脏数据样例

```bash
# 正常干线甩挂车货匹配批次（含 v1/v2 混用、Z/+08:00 混用、吨/公斤与 km/m 混用）
PYTHONPATH=src python3 -m freight_lane_features rank \
  --requests sample_data/lane_requests_normal.json \
  --export-lineage data/exports/normal_lineage.json

# 脏数据与边界样例（含负重量、未知单位、非法时间、OOD 异常报价、超时与空候选）
PYTHONPATH=src python3 -m freight_lane_features rank \
  --requests sample_data/lane_requests_dirty.json \
  --export-lineage data/exports/dirty_lineage.json

# 对比 v1 与 v2 在线特征契约演进与迁移视图
PYTHONPATH=src python3 -m freight_lane_features contract-diff --source v1 --target v2

# 契约换版控制：兼容激活 / 撤下 / 紧急回滚（同令牌只生效一次）/ 事件流水
PYTHONPATH=src python3 -m freight_lane_features contract-activate --version v2 --reason "平滑换版"
PYTHONPATH=src python3 -m freight_lane_features contract-withdraw --version v1 --reason "计价口径撤下"
PYTHONPATH=src python3 -m freight_lane_features contract-rollback \
  --target-version v1 --rollback-token rb-20261203-001 --reason "线上计价异常紧急回退"
PYTHONPATH=src python3 -m freight_lane_features contract-events --event-type EMERGENCY_ROLLBACK

# 按批次与发单裁定查询血缘台账（实际契约版本、摘要与理由均可复核）
PYTHONPATH=src python3 -m freight_lane_features inspect-lineage \
  --batch-id batch-xxxxxxxx --dispatch-decision DISPATCH_BLOCKED
```

### 3. 启动标准库 HTTP API 服务

```bash
PYTHONPATH=src python3 -m freight_lane_features serve --host 127.0.0.1 --port 8000
```

主要端点：
- `GET /healthz`：健康检查与 SQLite WAL 状态
- `GET /routes`：查询全部已注册路由
- `GET /api/v1/contracts` / `GET /api/v1/contracts/diff?source=v1&target=v2` / `GET /api/v1/contracts/events`
- `POST /api/v1/contracts/register`：注册或升级契约（已撤下版本不可同号复活）
- `POST /api/v1/contracts/activate`：按兼容性裁定激活（不兼容新版本返回 409 并登记拒绝事件）
- `POST /api/v1/contracts/withdraw`：撤下契约口径（台账保留，阻止新批次沿用）
- `POST /api/v1/contracts/rollback`：紧急回滚（同一 `rollback_token` 重试只生效一次）
- `POST /api/v1/rank-carriers`：批次钉选契约、精排并返回 `dispatch_adjudication` 发单裁定
- `GET /api/v1/lineage`（支持 `batch_id`、`dispatch_decision` 过滤）/ `POST /api/v1/lineage/export`

### 4. 容器运行

```bash
docker compose up --build
# 宿主机访问 http://127.0.0.1:18332/healthz
```

## 延伸文档

- [docs/DEPTH.md](docs/DEPTH.md)：功能模块清单、DAG 边界与工程陷阱登记表
- [docs/SPEC.md](docs/SPEC.md)：双版本特征契约、运价计算规则与 API 数据规范
