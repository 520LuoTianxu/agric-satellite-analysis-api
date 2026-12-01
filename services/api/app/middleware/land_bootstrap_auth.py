"""运维补数写入和地块搜索使用同一份服务端核验的基地范围。"""

import logging
from typing import Annotated

import httpx
from fastapi import Depends, Header, HTTPException

from app.core.config import settings


_JOINT_SESSION_PATH = "/bapi/auth-service/oauth/login/bmstoken/jointV2"


def _omit_joint_session_url(record: logging.LogRecord) -> bool:
    return _JOINT_SESSION_PATH not in record.getMessage()


# 联合登录的查询参数含凭证，只屏蔽该验证请求的 HTTP 客户端 URL 日志。
logging.getLogger("httpx").addFilter(_omit_joint_session_url)


def _body(response: httpx.Response):
    if response.status_code in {401, 403}:
        raise HTTPException(401, "运维登录已失效")
    response.raise_for_status()
    body = response.json()
    if not isinstance(body, dict):
        raise HTTPException(503, "运维身份服务返回无效")
    code = str(body.get("code", body.get("state", "")))
    if body.get("success") is False or code not in {"200", "0", ""}:
        raise HTTPException(401, "运维登录已失效")
    return body.get("data", body)


def _phone(raw: object) -> str:
    digits = "".join(ch for ch in str(raw or "") if ch in "0123456789")
    if digits.startswith("0086"):
        digits = digits[4:]
    elif len(digits) == 13 and digits.startswith("86"):
        digits = digits[2:]
    return digits


async def require_land_bootstrap_operator(
    authorization: Annotated[str | None, Header()] = None,
    requested_base: Annotated[str | None, Header(alias="Hr-Base-Id")] = None,
) -> frozenset[str]:
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(401, "需要运维登录")
    origin = (settings.land_bootstrap_auth_origin or settings.cdfinance_origin).rstrip(
        "/"
    )
    permitted_phones = {
        _phone(part) for part in settings.land_bootstrap_operator_phones.split(",")
    } - {""}
    # 由联合登录服务核验 BMS 登录并返回当前账号角色，再用该会话的农业凭证读取真实基地清单。
    # 前端传来的基地只能收窄这份清单；现有风险只读接口不使用此依赖。
    try:
        async with httpx.AsyncClient(base_url=origin, timeout=8.0) as client:
            profile = _body(
                await client.post(
                    _JOINT_SESSION_PATH,
                    params={"bmsToken": token.strip()},
                    headers={
                        "Authorization": "Basic c2VsbGVyOnNlbGxlcg==",
                        "Source-Channel": "WEB",
                    },
                )
            )
            village_token = (
                profile.get("villageToken") if isinstance(profile, dict) else None
            )
            if not isinstance(village_token, str) or not village_token.strip():
                raise HTTPException(401, "运维登录已失效")
            roles = profile.get("accountRoleList") or []
            # 仅使用联登角色返回的账号手机号，商户名和昵称可以编辑。
            phones = {
                _phone(role.get("accountMobile"))
                for role in roles
                if isinstance(role, dict)
            }
            if not permitted_phones.intersection(phones):
                raise HTTPException(403, "没有运维补数权限")
            bases = _body(
                await client.get(
                    "/agric-api/agriculture/baseinfo/list",
                    headers={
                        "Authorization": f"Bearer {village_token.removeprefix('Bearer ').strip()}",
                        "Hr-Base-Id": "-1",
                        "Source-Channel": "WEB",
                    },
                )
            )
    except (httpx.HTTPError, ValueError):
        # 不传播上游 HTTP 错误，避免日志或响应带出登录凭证。
        raise HTTPException(503, "运维身份服务暂不可用") from None
    rows = bases.get("rows", []) if isinstance(bases, dict) else bases
    allowed = frozenset(
        str(row["baseId"])
        for row in (rows or [])
        if isinstance(row, dict)
        and str(row.get("baseId", "")).isascii()
        and str(row.get("baseId", "")).isdecimal()
    )
    if requested_base:
        if requested_base not in allowed:
            raise HTTPException(403, "当前账号无权操作所选基地")
        return frozenset({requested_base})
    if not allowed:
        raise HTTPException(403, "当前账号没有可操作基地")
    return allowed


LandBootstrapScope = Annotated[frozenset[str], Depends(require_land_bootstrap_operator)]
