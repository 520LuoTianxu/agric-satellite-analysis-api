-- 地块风险第二期：扩展事件类型、动作和能力枚举。复用第一期表，不改正式双周报季窗，
-- 不改 alerts 现网推送。可重复执行。不要在本脚本中连接或修改生产库。
BEGIN;

ALTER TABLE agric_satellite.land_risk_jobs
    DROP CONSTRAINT IF EXISTS land_risk_jobs_capability_ck;
ALTER TABLE agric_satellite.land_risk_jobs
    ADD CONSTRAINT land_risk_jobs_capability_ck
    CHECK (capability IN (
        'ev20', 'ev01', 'ev02', 'ev03', 'ev04', 'ev05', 'ev06',
        'ev08', 'ev09', 'ev11', 'ev13', 'bundle'
    ));

ALTER TABLE agric_satellite.land_risk_events
    DROP CONSTRAINT IF EXISTS land_risk_events_type_ck;
ALTER TABLE agric_satellite.land_risk_events
    ADD CONSTRAINT land_risk_events_type_ck
    CHECK (risk_type IN (
        'growth_lag', 'patch_expansion', 'dual_season', 'season_status',
        'greenup_offset', 'emergence_gap', 'stable_low_zone',
        'post_rain_ponding', 'canopy_moisture', 'post_wind_lodging'
    ));

ALTER TABLE agric_satellite.land_risk_revisions
    DROP CONSTRAINT IF EXISTS land_risk_revisions_action_ck;
ALTER TABLE agric_satellite.land_risk_revisions
    ADD CONSTRAINT land_risk_revisions_action_ck
    CHECK (action_kind IN (
        'none', 'view_anomaly', 'view_season_bounds', 'compare_patches',
        'view_greenup', 'view_ponding', 'compare_wind',
        'toggle_stable_low', 'view_moisture'
    ));

COMMENT ON CONSTRAINT land_risk_events_type_ck ON agric_satellite.land_risk_events IS
    '第二期新增 greenup_offset（监测，默认不进预警）、emergence_gap、stable_low_zone（工具图层）、post_rain_ponding（09 附在同一事件）、canopy_moisture、post_wind_lodging。';

COMMIT;
