"""下载机风险观测挂钩：只组装结构化观测并随结果报送，不直连 API 库。"""

from app.land_risk.observations import attach_risk_observations, build_risk_observations

__all__ = ["attach_risk_observations", "build_risk_observations"]
