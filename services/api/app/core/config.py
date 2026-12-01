"""agric-satellite-analysis API - Core configuration."""

from dotenv import load_dotenv
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from agric_satellite_analysis_common.weather_window import DEFAULT_WEATHER_BACKFILL_DAYS

# 容器/ABflow 往往只提供 .env 文件，不 export 到进程环境。
load_dotenv()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", extra="ignore", env_ignore_empty=True
    )

    # Database
    database_url: str = "postgresql+asyncpg://openfarm:openfarm_dev@db:5432/openfarm"
    database_url_sync: str = ""
    # 数据库只保留 agric_satellite；应用表、扩展和 Alembic 版本表均在此 schema。
    database_schema: str = "agric_satellite"
    # 连接池：/health、claim、后台循环共用；用尽时请求排队 pool_timeout 秒。
    db_pool_size: int = 10
    db_max_overflow: int = 10
    db_pool_timeout_seconds: float = 10.0
    # 服务端超时（毫秒，0=不限制）：防止行锁等待/卡住的事务长期占用连接拖垮单进程 API。
    db_lock_timeout_ms: int = 10_000
    db_idle_in_transaction_timeout_ms: int = 120_000
    db_statement_timeout_ms: int = 0
    # 同时处理的 claim 请求上限；超过时快速返回 503，避免下载机并发 claim 占满连接池。
    work_claim_max_concurrency: int = 6
    work_claim_wait_seconds: float = 3.0

    # External agricultural source (API machine only; never passed to download workers).
    mysql_source_enabled: bool = False
    mysql_source_url: str = ""
    mysql_sync_timezone: str = "Asia/Shanghai"
    mysql_sync_batch_size: int = 500
    mysql_sync_rs_months: int = 24
    mysql_sync_processing_window_km: float = 10.0

    # Redis
    redis_url: str = "redis://redis:6379/0"

    # JWT
    openfarm_jwt_secret: str = "change-me"
    jwt_algorithm: str = "HS256"
    jwt_ttl_seconds: int = 3600  # 1 hour

    # Object storage backend: Aliyun OSS only.
    storage_backend: str = "oss"

    # Aliyun OSS (default primary backend)
    oss_region: str = "oss-cn-beijing"
    oss_endpoint: str = "https://oss-cn-beijing.aliyuncs.com"
    oss_access_key_id: str = ""
    oss_access_key_secret: str = ""
    oss_bucket: str = "agric-dev"
    # Fixed product directory for S1/S2 parcel JSON
    oss_prefix: str = "s1s2_parcel/json/"

    # CORS
    cors_origins: str = "http://localhost:3000"

    # STAC
    stac_api_url: str = "https://earth-search.aws.element84.com/v1"

    # TiTiler
    titiler_internal_url: str = "http://tiler:80"
    titiler_public_url: str = "http://localhost:8080"

    # Weather (Open-Meteo)
    open_meteo_forecast_url: str = "https://api.open-meteo.com/v1/forecast"
    open_meteo_archive_url: str = "https://archive-api.open-meteo.com/v1/archive"
    open_meteo_api_key: str = ""
    weather_backfill_days: int = DEFAULT_WEATHER_BACKFILL_DAYS
    weather_batch_size: int = 50
    weather_gdd_base_temp: float = 10.0
    weather_heat_stress_threshold: float = 32.0

    # Index Backfill
    index_backfill_months: int = 60
    index_backfill_chunk_days: int = 90
    index_weekly_batch_size: int = 50
    # 批量遥感共享同一组/窗口构造与逐条MQ发布，限制单次请求的总Job数量。
    satellite_batch_max_jobs: int = Field(default=5_000, ge=1)

    # Soil Data
    soilgrids_wcs_base_url: str = "https://maps.isric.org/mapserv"
    polaris_s3_bucket: str = "polaris-soil-data"
    soil_fetch_timeout_seconds: int = 60
    soil_source_priority: str = "auto"  # auto | soilgrids | polaris

    # cdfinance / 中和农信 analyzeSoilV2 (NPK) + groupSiteAdmission.
    # Token is NEVER stored here — callers pass Bearer at request time.
    # App key is a public H5 header. Use joint-venture-test base for test.
    cdfinance_soil_base_url: str = "https://joint-venture.cdfinance.com.cn/agric-api"
    cdfinance_app_key: str = "83f94deg-k4d3-5gc4-0a6d-fd995a6f03g5"
    cdfinance_channel_net: str = "H5"
    cdfinance_hr_base_id: str = "38"
    cdfinance_origin: str = "https://joint-venture.cdfinance.com.cn"
    cdfinance_referer: str = "https://joint-venture.cdfinance.com.cn/"
    cdfinance_soil_timeout_seconds: int = 60

    # Email (Resend)
    resend_api_key: str = ""
    resend_from_email: str = "agric-satellite-analysis <noreply@openfarm.app>"
    app_url: str = "http://localhost:3000"

    # 运维补数使用真实联合登录账户；配置测试网关请使用 LAND_BOOTSTRAP_AUTH_ORIGIN。
    land_bootstrap_auth_origin: str = ""
    land_bootstrap_operator_phones: str = "18390205173,13138866911,19118960778"

    # Internal download-host control plane (HTTP claim). Never expose to browsers.
    # WORK_QUEUE_MODE: legacy = MQ/Celery only; claim = work_items only;
    # dual = insert work_items AND keep MQ publish (transition).
    internal_api_token: str = ""
    work_queue_mode: str = "legacy"
    work_lease_seconds: int = 600
    work_claim_default_limit: int = 1
    work_reaper_on_claim: bool = True

    # Winter-wheat biweekly trigger APIs, served by this API machine.
    # Default on. Set BIWEEKLY_API_ENABLED=0 or false to disable.
    # BIWEEKLY_DEV_AUTH is a local/internal switch only and
    # must not be shipped as-is to production (不能原样上生产).
    # These routes never use AUTH_DISABLED / anonymous get_current_user.
    biweekly_api_enabled: bool = True
    biweekly_dev_auth: bool = False
    biweekly_jwt_secret: str = ""
    biweekly_allowed_lands: str = ""
    biweekly_allowed_tenants: str = ""
    biweekly_pack_root: str = ""
    biweekly_work_dir: str = ""
    # Stay false until a real, local-safe download-host claim path exists.
    # Setting this true does not publish to production MQ; the router refuses.
    biweekly_dispatch_to_production: bool = False

    # 地块风险开关默认打开；环境变量仍可显式关闭。
    # 打开评估后，产品入库成功路径会登记输入；带结构化观测时才发布结果。
    # 正式预警投影默认打开。打开后若投影路径接通，可能自动写入现网 alerts 通知。
    # 读写仍可分别启用，暂停重算时仍可查询已发布历史。
    land_risk_read_enabled: bool = True
    land_risk_eval_enabled: bool = True
    land_risk_alert_projection_enabled: bool = True


settings = Settings()
