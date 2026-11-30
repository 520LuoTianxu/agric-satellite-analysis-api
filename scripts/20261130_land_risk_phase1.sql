-- 地块风险第一期：影像证据、长势掉队、斑块回放、双季归属与已发布结果读取。
-- 新表，不改正式双周报季窗，不改 alerts 现网推送。可重复执行。
-- 不要在本脚本中连接或修改生产库；只作为仓库内迁移脚本提交。
BEGIN;

CREATE TABLE IF NOT EXISTS agric_satellite.land_risk_inputs (
    id uuid PRIMARY KEY DEFAULT uuid_generate_v4(),
    land_id text NOT NULL REFERENCES agric_satellite.land_parcels(land_id),
    source_type text NOT NULL,
    source_id text NOT NULL,
    source_version text NOT NULL,
    input_signature text NOT NULL,
    observed_at timestamptz,
    available_at timestamptz NOT NULL,
    payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT land_risk_inputs_source_type_ck
        CHECK (source_type IN (
            's2_clear', 's2_decloud', 's1', 'weather', 'planting_boundary'
        )),
    CONSTRAINT land_risk_inputs_uniq
        UNIQUE (land_id, source_type, source_id, source_version)
);

CREATE INDEX IF NOT EXISTS land_risk_inputs_land_available_idx
    ON agric_satellite.land_risk_inputs (land_id, available_at DESC);

COMMENT ON TABLE agric_satellite.land_risk_inputs IS
    '规范化风险输入。同一产品经不同入库路径只用 source 标识登记一次。';
COMMENT ON COLUMN agric_satellite.land_risk_inputs.available_at IS
    '输入在系统可读的时间，用于调度和无穿越回测，不是过境时间。';

CREATE TABLE IF NOT EXISTS agric_satellite.land_risk_jobs (
    id uuid PRIMARY KEY DEFAULT uuid_generate_v4(),
    land_id text NOT NULL REFERENCES agric_satellite.land_parcels(land_id),
    season_id text,
    capability text NOT NULL,
    algorithm_version text NOT NULL,
    input_signature text NOT NULL,
    status text NOT NULL DEFAULT 'pending',
    available_at timestamptz NOT NULL,
    attempts integer NOT NULL DEFAULT 0,
    last_error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz,
    CONSTRAINT land_risk_jobs_capability_ck
        CHECK (capability IN ('ev20', 'ev01', 'ev02', 'ev04', 'bundle')),
    CONSTRAINT land_risk_jobs_status_ck
        CHECK (status IN ('pending', 'processing', 'completed', 'failed')),
    CONSTRAINT land_risk_jobs_uniq
        UNIQUE (land_id, capability, algorithm_version, input_signature)
);

CREATE INDEX IF NOT EXISTS land_risk_jobs_pending_idx
    ON agric_satellite.land_risk_jobs (status, available_at)
    WHERE status IN ('pending', 'failed');

COMMENT ON TABLE agric_satellite.land_risk_jobs IS
    '风险待算登记。用户访问不现算；产品就绪后由后台幂等评估。';

CREATE TABLE IF NOT EXISTS agric_satellite.land_risk_season_snapshots (
    id uuid PRIMARY KEY DEFAULT uuid_generate_v4(),
    land_id text NOT NULL REFERENCES agric_satellite.land_parcels(land_id),
    season_id text NOT NULL,
    crop_label text,
    crop_confirmed boolean NOT NULL DEFAULT false,
    attribution_source text NOT NULL,
    start_date date NOT NULL,
    end_date date,
    confidence text,
    windows jsonb NOT NULL DEFAULT '[]'::jsonb,
    algorithm_version text NOT NULL,
    as_of timestamptz NOT NULL,
    is_current boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT land_risk_season_source_ck
        CHECK (attribution_source IN ('record', 'plan', 'optical_constraint')),
    CONSTRAINT land_risk_season_current_uniq
        UNIQUE (land_id, season_id, algorithm_version, as_of)
);

CREATE INDEX IF NOT EXISTS land_risk_season_land_current_idx
    ON agric_satellite.land_risk_season_snapshots (land_id, is_current);

COMMENT ON TABLE agric_satellite.land_risk_season_snapshots IS
    '风险侧种植季归属快照。记录和方案优先，光学只做约束，不改写正式双周报季窗。';
COMMENT ON COLUMN agric_satellite.land_risk_season_snapshots.crop_confirmed IS
    '无播种/收获/方案时不得把光学窗当成已确认作物季。';

CREATE TABLE IF NOT EXISTS agric_satellite.land_risk_events (
    id uuid PRIMARY KEY DEFAULT uuid_generate_v4(),
    land_id text NOT NULL REFERENCES agric_satellite.land_parcels(land_id),
    season_id text NOT NULL,
    risk_type text NOT NULL,
    event_key text NOT NULL,
    lifecycle text NOT NULL,
    current_revision_id uuid,
    first_observed_at timestamptz,
    last_observed_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT land_risk_events_type_ck
        CHECK (risk_type IN (
            'growth_lag', 'patch_expansion', 'dual_season', 'season_status'
        )),
    CONSTRAINT land_risk_events_lifecycle_ck
        CHECK (lifecycle IN (
            'open', 'monitoring', 'recovered', 'expired', 'archived'
        )),
    CONSTRAINT land_risk_events_uniq
        UNIQUE (land_id, season_id, risk_type, event_key)
);

CREATE INDEX IF NOT EXISTS land_risk_events_land_season_idx
    ON agric_satellite.land_risk_events (land_id, season_id, updated_at DESC);

COMMENT ON TABLE agric_satellite.land_risk_events IS
    '风险事件主记录。同地块同季同类同事件键持续更新，历史改判只追加修订。';

CREATE TABLE IF NOT EXISTS agric_satellite.land_risk_revisions (
    id uuid PRIMARY KEY DEFAULT uuid_generate_v4(),
    event_id uuid NOT NULL REFERENCES agric_satellite.land_risk_events(id) ON DELETE CASCADE,
    revision_no integer NOT NULL,
    judgment_status text NOT NULL,
    card_status text NOT NULL,
    summary_text text NOT NULL,
    action_label text,
    action_kind text NOT NULL DEFAULT 'none',
    observed_at timestamptz,
    available_at timestamptz NOT NULL,
    evaluated_at timestamptz NOT NULL,
    published_at timestamptz,
    as_of timestamptz NOT NULL,
    algorithm_version text NOT NULL,
    input_version text NOT NULL,
    evidence jsonb NOT NULL DEFAULT '{}'::jsonb,
    published boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT land_risk_revisions_judgment_ck
        CHECK (judgment_status IN (
            'candidate', 'observed', 'needs_review', 'none'
        )),
    CONSTRAINT land_risk_revisions_card_status_ck
        CHECK (card_status IN (
            'observed_anomaly', 'waiting_input', 'insufficient_data',
            'recovered', 'no_new_risk'
        )),
    CONSTRAINT land_risk_revisions_action_ck
        CHECK (action_kind IN (
            'none', 'view_anomaly', 'view_season_bounds', 'compare_patches'
        )),
    CONSTRAINT land_risk_revisions_uniq UNIQUE (event_id, revision_no)
);

CREATE INDEX IF NOT EXISTS land_risk_revisions_event_idx
    ON agric_satellite.land_risk_revisions (event_id, revision_no DESC);

COMMENT ON TABLE agric_satellite.land_risk_revisions IS
    '不可变风险修订。迟到影像只追加新修订，不改写已发布告警审计字段。';
COMMENT ON COLUMN agric_satellite.land_risk_revisions.as_of IS
    '评估截止时刻已合法可用的输入版本时间。';
COMMENT ON COLUMN agric_satellite.land_risk_revisions.published_at IS
    '该修订首次对页面可见的时间。后续修订不得回改本行。';

ALTER TABLE agric_satellite.land_risk_events
    DROP CONSTRAINT IF EXISTS land_risk_events_current_revision_fk;
ALTER TABLE agric_satellite.land_risk_events
    ADD CONSTRAINT land_risk_events_current_revision_fk
    FOREIGN KEY (current_revision_id)
    REFERENCES agric_satellite.land_risk_revisions(id)
    DEFERRABLE INITIALLY DEFERRED;

CREATE TABLE IF NOT EXISTS agric_satellite.land_risk_evidence_scenes (
    id uuid PRIMARY KEY DEFAULT uuid_generate_v4(),
    land_id text NOT NULL REFERENCES agric_satellite.land_parcels(land_id),
    source_type text NOT NULL,
    source_id text NOT NULL,
    source_version text NOT NULL,
    observed_at timestamptz,
    available_at timestamptz NOT NULL,
    evaluated_at timestamptz NOT NULL,
    qualified boolean NOT NULL,
    is_decloud boolean NOT NULL DEFAULT false,
    gap_days integer,
    quality jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT land_risk_evidence_scenes_uniq
        UNIQUE (land_id, source_type, source_id, source_version)
);

CREATE INDEX IF NOT EXISTS land_risk_evidence_scenes_land_idx
    ON agric_satellite.land_risk_evidence_scenes (land_id, observed_at DESC);

COMMENT ON TABLE agric_satellite.land_risk_evidence_scenes IS
    '影像证据卡（能力 20）。质量与缺口是证据状态，不单独构成业务告警。';

COMMIT;
