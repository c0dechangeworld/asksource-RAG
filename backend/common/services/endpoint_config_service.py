"""命名端点清单的通用底座：嵌入/LLM/重排序/VLM 各服务域共享的 CRUD + "选一"机制。

配置域同构（设计决策 2026-11"配置域统一"）：每条配置 = label + base_url + model（选填）+
api_key 自由登记，可存多条，但同时只有一条被"选用"（default/active 指针）——
model 留空时各域实发请求均不携带 model 字段（部分代理/自建 API 不需该配置）；
差异只剩校验方式与附带字段，由子类的 validate() 钩子表达：
- LLM：实发最小 chat，无附带字段；
- 嵌入：实发最小 embeddings，返回 {"dim": 实测维度} 随包落库（注册表退役后，
  维度事实源就是端点自己校验那次的返回值）；
- 重排序：实发最小 rerank，无附带字段（消费链路待检索侧接线）；
- VLM：实发最小带图 chat（验图文输入链路），无附带字段（消费链路在 vector 侧：
  OpenAICompatVisionExtractor，chunk 经 /vector/v1/vision/* 用它）。

存储形态：一条配置整包 Fernet 密文存一行（key 命名空间按服务分域：
llm_endpoint:<id> / embedding_endpoint:<id> / rerank_endpoint:<id> / vlm_endpoint:<id>，
与旧的 embedding_api_key:* 互不串域）。
选用位刻意不用端点前缀（防被 list_by_prefix 误列为一条端点），存加密裸 id。

校验契约（各域一致）：校验通过才落库；失败 400 透出 detail，更新失败旧配置
原样保留；首条自动置选用；删掉选用位则顺延最早剩余项。
"""
from __future__ import annotations

import json
import logging
import uuid
from typing import Any, ClassVar

from sqlalchemy.ext.asyncio import AsyncSession

from common.core.crypto import decrypt_secret, encrypt_secret
from common.repositories.system_setting_repo import SystemSettingRepository
from common.services.system_setting_service import SystemSettingError, mask_key

logger = logging.getLogger(__name__)

# 校验请求超时：超管在表单前等待，15s 足够判定"通不通"，不该挂住请求线程
VALIDATE_TIMEOUT = 15.0


class EndpointConfigService:
    """端点清单业务层。明文 key 只在子类 validate() 与出请求的适配层之间流动。"""

    #: 端点行前缀，如 "llm_endpoint:"；子类必须覆写
    prefix: ClassVar[str] = ""
    #: 选用位 key；子类必须覆写，且必须避开自己的 prefix
    default_key: ClassVar[str] = ""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._repo = SystemSettingRepository(session)

    # ---------- 子类钩子 ----------
    async def validate(
        self, *, label: str, base_url: str, model: str, api_key: str
    ) -> dict[str, Any]:
        """校验端点连通性；不通抛 SystemSettingError。返回随包落库的附带字段。"""
        raise NotImplementedError

    # ---------- 内部 ----------
    def _decode(self, setting_key: str, value: str) -> dict[str, Any] | None:
        """密文 → 配置 dict；解不开/JSON 坏返回 None（调用方跳过并告警，不整屏炸）。"""
        try:
            return json.loads(decrypt_secret(value))
        except (ValueError, json.JSONDecodeError):
            logger.warning(
                "%s 端点 %s 密文不可解（SECRET_KEY 变更？），列表中跳过",
                self.prefix, setting_key,
            )
            return None

    async def _rows(self) -> list[tuple[str, dict[str, Any]]]:
        """(id, 配置) 列表，按创建序；坏行已滤。"""
        out: list[tuple[str, dict[str, Any]]] = []
        for row in await self._repo.list_by_prefix(self.prefix):
            data = self._decode(row.setting_key, row.value_encrypted)
            if data is not None:
                out.append((row.setting_key.removeprefix(self.prefix), data))
        return out

    async def _default_id(self) -> str | None:
        row = await self._repo.get(self.default_key)
        if row is None:
            return None
        try:
            return decrypt_secret(row.value_encrypted)
        except ValueError:
            return None

    # ---------- 管理侧（超管面板） ----------
    async def list_endpoints(self) -> list[dict[str, Any]]:
        """回显清单：key 永远 masked；base_url/model 及附带字段（如 dim）明文出。"""
        default_id = await self._default_id()
        out = []
        for row in await self._repo.list_by_prefix(self.prefix):
            data = self._decode(row.setting_key, row.value_encrypted)
            if data is None:
                continue
            eid = row.setting_key.removeprefix(self.prefix)
            out.append({
                "id": eid,
                **{k: v for k, v in data.items() if k != "api_key"},
                "masked_api_key": mask_key(data.get("api_key", "")),
                "is_default": eid == default_id,
                "updated_at": row.update_time,
            })
        return out

    async def _persist(
        self, eid: str, *, label: str, base_url: str, model: str, api_key: str,
        actor_id: int, actor_name: str,
    ) -> None:
        """validate → 整包加密落库（附带字段合并进包）。"""
        extras = await self.validate(label=label, base_url=base_url, model=model, api_key=api_key)
        await self._repo.upsert(
            self.prefix + eid,
            encrypt_secret(json.dumps({
                "label": label.strip(), "base_url": base_url,
                "model": model.strip(), "api_key": api_key.strip(),
                **extras,
            })),
            actor_id=actor_id, actor_name=actor_name,
        )

    async def create(
        self, *, label: str, base_url: str, model: str, api_key: str,
        actor_id: int, actor_name: str,
    ) -> str:
        """校验通过才落库；首条自动置选用。返回新端点 id。"""
        base_url = base_url.strip().rstrip("/")
        eid = uuid.uuid4().hex[:12]
        await self._persist(
            eid, label=label, base_url=base_url, model=model, api_key=api_key,
            actor_id=actor_id, actor_name=actor_name,
        )
        if await self._default_id() is None:  # 首条即选用，消费链路从这读
            await self._set_default_row(eid, actor_id=actor_id, actor_name=actor_name)
        await self._session.commit()
        return eid

    async def update(
        self, eid: str, *, label: str, base_url: str, model: str,
        api_key: str | None, actor_id: int, actor_name: str,
    ) -> None:
        """整条覆盖更新；api_key 传 None/空 = 沿用库内旧 key（改地址免重填）。

        重新校验用合并后的最终三样——旧 key 配新地址同样可能 401，
        校验不过整条不落，旧配置原样保留（更新失败不是破坏性操作）。
        """
        row = await self._repo.get(self.prefix + eid)
        if row is None:
            raise SystemSettingError("端点不存在或已删除", 404)
        old = self._decode(row.setting_key, row.value_encrypted)
        if old is None:
            raise SystemSettingError("旧配置无法解密（SECRET_KEY 变更），请删除后重新添加", 409)
        key = (api_key or "").strip() or old["api_key"]
        base_url = base_url.strip().rstrip("/")
        await self._persist(
            eid, label=label, base_url=base_url, model=model, api_key=key,
            actor_id=actor_id, actor_name=actor_name,
        )
        await self._session.commit()

    async def delete(self, eid: str, *, actor_id: int, actor_name: str) -> None:
        """软删一条端点；删的是选用位则顺延提升最早剩余项，无剩余则清空。"""
        hit = await self._repo.soft_delete(
            self.prefix + eid, actor_id=actor_id, actor_name=actor_name
        )
        if not hit:
            raise SystemSettingError("端点不存在或已删除", 404)
        if (await self._default_id()) == eid:
            remaining = await self._rows()
            if remaining:
                await self._set_default_row(
                    remaining[0][0], actor_id=actor_id, actor_name=actor_name
                )
            else:
                await self._repo.soft_delete(
                    self.default_key, actor_id=actor_id, actor_name=actor_name
                )
        await self._session.commit()

    async def set_default(self, eid: str, *, actor_id: int, actor_name: str) -> None:
        """切换选用端点；目标必须存在。"""
        if not any(x[0] == eid for x in await self._rows()):
            raise SystemSettingError("端点不存在或已删除", 404)
        await self._set_default_row(eid, actor_id=actor_id, actor_name=actor_name)
        await self._session.commit()

    async def _set_default_row(self, eid: str, *, actor_id: int, actor_name: str) -> None:
        await self._repo.upsert(
            self.default_key, encrypt_secret(eid),
            actor_id=actor_id, actor_name=actor_name,
        )

    # ---------- 消费侧 ----------
    async def get_active_endpoint(self) -> dict[str, Any] | None:
        """选用端点的完整配置（含明文 api_key），供装配层注入。

        取不到/解不开返回 None，坏状态交装配层统一报错，不在半途吞。
        选用位悬空（指向已删端点）时回退最早创建的一条。
        """
        rows = await self._rows()
        if not rows:
            return None
        default_id = await self._default_id()
        for eid, data in rows:
            if eid == default_id:
                return {"id": eid, **data}
        eid, data = rows[0]  # 选用位缺失/悬空：回退最早一条
        return {"id": eid, **data}

    async def has_any_endpoint(self) -> bool:
        """本域登记过至少一条端点？**只看行在不在，不解密**。

        与 get_active_endpoint 分写而不是“拿它回不回 None 当存在性”：后者要跳进
        decrypt_secret，而 chunk 服务恰好没有这个能力（镜像不装 cryptography、不注入
        SECRET_KEY，见 chunk_service/requirements.txt 与 .env.example 的那段注释）。
        装配层只需要“有没有人配过 VLM”来决定注不注入提取器，密文能不能解开是消费方
        （vector）到时候真正去解那一下才该报的事——在这里把它提前成“没有”，等于把
        SECRET_KEY 变更这类配置事故藏起来。

        也不顺带看选用位：选用位悬空时 get_active_endpoint 会回退最早一条，那边可用而这里
        多筛一道只会把可用误判成不可用。
        """
        return bool(await self._repo.list_by_prefix(self.prefix))
