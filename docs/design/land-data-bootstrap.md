# 单地块一键补数下发

`POST /v1/lands/{land_id}/data-bootstrap` 是认证后的人工触发入口。调用方只需提供起始时间 `start`（日期或 ISO 时间）；`end` 可选，缺省为当前 `Asia/Shanghai`。接口只针对路径中的一个 `land_id`，不会扩大到整个基地。

## 鉴权

要求 `Hr-Base-Id`，并按 `land_parcels.base_id` 隔离（与风险读接口同一套 `get_risk_context` / `authorized_land`）。不走 `AUTH_DISABLED` 匿名绕过。跨基地或地块不存在时一律返回 404。

## 下发，而不是同步拉完

接口在任务入队后立即返回，不等待卫星下载、天气或土壤拉取完成。响应包含时间窗、父任务 `request_job_id`，以及卫星、天气、土壤、风险四侧的 `queued` / `skipped` 状态、原因和已下发的 Job / work_item / MQ task id。

用户触发的补数一律设置 `bypass_schedule_land_filter=True`，避免被定时任务的面积（及历史基地）过滤跳过。本接口不把任何地块编号当作默认参照。

## 复用的既有管线

- 卫星：既有 10km 共享窗口 `create_satellite_batch_jobs` / `work_items(type=satellite_batch)`，传感器 S1 与 S2。边界无效或无法规划时跳过，并写明原因。
- 天气：既有 `weather_backfill`。历史窗口沿用 Open-Meteo 归档规则（结束日不晚于昨天，最长 3660 天）；窗口不适用时跳过，不假装拉成功。
- 土壤：既有 `soil_fetch`，刷新当前剖面（SoilGrids/Polaris）。这不是历史时间序列，也不包含化验室氮磷钾或有机碳专线；那些能力若未走本管线，不会在成功态里出现。
- 风险：登记既有 `land_risk_jobs`（`stored-products` 签名），由 API 本机 worker 根据已入库产品评估。不新增一种 work_item 类型。下载机仍通过既有 Internal HTTP（`POST /v1/internal/land-risk/evaluate`）或场景回执交付观测。

全局 `LAND_RISK_EVAL_ENABLED` 与预警投影/推送开关保持默认关闭。调用本接口即为该地块、该时间窗显式登记风险任务；后续落在窗口内的回执在全局开关关闭时也会继续登记，但不会因此打开全量自动评估。

缺测不写「无风险」。不编造产量、受灾面积、氮或有机碳。

## 窗口内已有数据跳过、只补缺口

不要因为地块曾经有过任何数据就把整段请求跳掉。判定单位是请求时间窗内的产品或日期：

- 卫星：查询 `parcel_scene_products` 中该窗、该传感器的已入库非去云日期。按既有 10km `satellite_batch` 切块规划后，整段日期都已入库的块不再下发 work_items；只为仍有缺失日期或缺失传感器的块排队，且 `force=False`，下载机不会重下已有日期。若所有块都已覆盖，则 `skipped`，原因 `satellite_already_present`。
- 天气：在 Open-Meteo 归档窗口内，已有可用 `weather_daily`（至少有气温或降水）的日期跳过，只为缺失日（合并成连续缺口）下发 `weather_backfill`。窗口日全部已有则 `skipped`，原因 `weather_already_present`。
- 土壤：现有管线刷新当前剖面，不是历史序列。已有可用 `soil_field_summary` 或 `soil_profiles` 时 `skipped`，原因 `soil_profile_present`，不会假装拉历史土壤，也不编造 NPK/有机碳。
- 风险：若已有基于相同已入库产品完成或在途的 `stored-products` 任务，且此后没有更新的影像入库或天气更新，则 `skipped`（`risk_already_evaluated` 或 `risk_already_queued`）。新产品到位或输入变更时仍登记。缺测不写「无风险」。
