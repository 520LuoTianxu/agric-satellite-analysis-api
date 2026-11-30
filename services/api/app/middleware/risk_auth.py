"""风险读接口鉴权：按租户基地划分范围，不走 AUTH_DISABLED 匿名绕过。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from fastapi import Header, HTTPException


@dataclass(frozen=True)
class RiskContext:
    base_id: str
    user_id: str | None


def _require_id(value: str | None, max_length: int, detail: str) -> str:
    text = (value or "").strip()
    if (
        len(text) > max_length
        or not text.isascii()
        or not text.isdecimal()
        or int(text) <= 0
    ):
        raise HTTPException(400, detail)
    return str(int(text))


async def get_risk_context(
    hr_base_id: Annotated[str | None, Header(alias="Hr-Base-Id")] = None,
    account_id: Annotated[str | None, Header(alias="X-Account-Id")] = None,
) -> RiskContext:
    """Hr-Base-Id 必填；账号 ID 在祥禾只读入口可缺省，但不能跨基地读。"""
    base_id = _require_id(hr_base_id, 64, "缺少或无效的租户基地 ID（Hr-Base-Id）")
    user_id = None
    if account_id and account_id.strip():
        user_id = _require_id(account_id, 128, "缺少或无效的账号 ID（X-Account-Id）")
    return RiskContext(base_id=base_id, user_id=user_id)
