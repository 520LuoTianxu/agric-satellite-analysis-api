# 第二期风险观测报送契约

下载机不连接 API Postgres / 远程 Redis，也不把风险评估登记为新的 `work_item` 类型。已有下载和处理任务仍走 `work_items`；风险评估走 `land_risk_jobs`。产品入库后，下载机通过内部 HTTP 把结构化观测放在结果 `extras.risk_observations` 中，或直接 `POST /v1/internal/land-risk/evaluate`。API 评估规则并落库；前端只读已发布结果。

开关默认打开：`LAND_RISK_READ_ENABLED`、`LAND_RISK_EVAL_ENABLED`、`LAND_RISK_ALERT_PROJECTION_ENABLED`、下载机 `LAND_RISK_SUBMIT_ENABLED`。环境变量仍可显式关闭。

## 报文

`risk_observations` 可包含第一期字段（`observations`、`quality`、`records`、`plans`、`optical_windows`、`rain_windows`）以及第二期可选对象：

| 字段 | 能力 | 说明 |
| --- | --- | --- |
| `greenup` | 03 | 遥感增绿中点与不确定度。禁止用 2 km 环做早晚时差。 |
| `emergence` | 05 | 播种日或估计窗口、整田是否见绿、相对偏低斑。无播种日不编缺苗面积。 |
| `fingerprint` | 06 | 可比较季数、`core_area_ha`、图层 GeoJSON。不足 3 季不生成图层。 |
| `ponding` / `ponding_events` | 08/09 | 降雨窗、7 日内是否有合格影像、MNDWI/S1、是否确认受淹。09 的退水/恢复斜率附在同一事件，不另开卡。 |
| `moisture` | 11 | NDMI、NDVI、残差、近 15 日降水减 ET0、独立观测次数。不断言根区缺水。 |
| `wind_events` | 13 | 大风日、风前/风后光学与同轨雷达、是否已排除物候。 |

各二期对象可附带 `available_at`（含时区的生成或入库时间）。重放历史时仅使用该截面已可用的资料，省略时按本次评估截面接收。事件的观测日期来自对应证据日期，另行保存评估日。日期粒度无法确认同日影像在降雨或大风结束后，因此雨后使用雨停后的 7 个自然日，风前风后按日期严格夹住大风日。风后预警还需要达到试运行风速和同轨雷达变化筛选线，并结合光学变化和物候排除结果。上游应只报送满足质量条件且彼此独立的观测。

作季按同季记录和方案归属。仅凭光学峰值日期不给作物定名，春玉米和未区分类型的玉米暂不套夏玉米生育期。NDMI 残差缺失时返回资料不足。

缺字段表示尚未计算，不能解释成「无风险」「无积水」或「无倒伏」。不要编造产量、受灾面积、氮含量或有机碳。

## 当前缺口

下载机尚未完整接入像元级计算：01/02 斑块、05 缺绿斑、06 稳定低位区栅格、08 明水范围、11 像元 NDMI 残差、13 成片倒伏差分。本分支提供契约、组装函数和 `cache_scene_result_http` 挂钩；只有调用方已经算出上述字段，且未关闭 `LAND_RISK_SUBMIT_ENABLED` 时才会随结果报送。
