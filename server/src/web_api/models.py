"""Web 后端 · Pydantic 请求体模型（从 main.py 迁出，零语义改动）。"""
from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


class LoginReq(BaseModel):
    username: str
    password: str

class UserCreate(BaseModel):
    username: str
    password: str
    role: str = "viewer"

class StrategyConfig(BaseModel):
    id: str
    name: str
    description: str = ""
    type: str
    symbol: str
    adapter: str
    enabled: bool = True
    factors: list = []
    aggregator: dict = {}
    risk: dict = {}
    params: dict = {}
    drive_freq: str = "bar_minute"   # 批200：on_bar 驱动频率
    signal_freq: str = ""            # 批202 MTF：决策频率（空=单频）
    exec_freq: str = ""              # 批202 MTF：执行频率（空=单频）
    exec_timing: str = ""    # 批235：''=auto(按市场默认)/immediate/next_open/next_vwap
    exec_vwap_min: int = 5   # 批235：1..60，仅 next_vwap 生效
    # 批203 通用多周期（前端实际写入这两字段）
    freqs: list = []
    subscribes_tick: bool = False
    trigger_on: str | None = None   # 批232：多事件源 combo 显式触发源（token/any/空）
    derived_from: str = ""

class InviteReq(BaseModel):
    email: str
    lang: str = "en"

class RegisterReq(BaseModel):
    token: str
    username: str
    password: str
    nickname: str = ""          # 批11：邀请开通四字段（选填）
    avatar: str = ""            # 批11：头像 dataURL base64（选填，注册成功后落盘）
    lang: str = "en"

class ForgotReq(BaseModel):
    email: str
    lang: str = "en"


class EmailChangeReq(BaseModel):   # 批20：验证成功才改（无中间态）
    new_email: str
    current_password: str
    lang: str = "en"


class EmailConfirmReq(BaseModel):
    token: str


class PhoneCodeReq(BaseModel):   # 批30：手机号验证码修改（码绑死手机——存侧 {code,phone}，change 不收 body 手机号）
    phone: str
    current_password: str


class PhoneChangeReq(BaseModel):
    code: str

class ResetReq(BaseModel):
    token: str
    new_password: str

class ChangePwdReq(BaseModel):
    old_password: str
    new_password: str

class ChatReq(BaseModel):
    """D35 P0-4 M20 Web 聊天请求体：仅 content/conversation_id?；channel 由服务端钉死。

    声明可选 `channel` 字段供 M20 判定自报并返 `403 TOOL_DENIED`（先于其余字段 422），
    其余未知字段由 `extra="forbid"` 拒放。
    """
    model_config = {"extra": "forbid"}
    content: str
    conversation_id: str | None = None
    channel: str | None = None

class LLMModelReq(BaseModel):
    name: str
    provider: str
    model: str
    api_key: str = ""
    base_url: str
    context_window: int = Field(32768, ge=0, le=2_000_000)      # 批36b-α：模型层值域（0=用模型缺省）
    supports_tools: bool = True
    max_input_tokens: int | None = Field(None, ge=0, le=2_000_000)
    max_output_tokens: int | None = Field(None, ge=0, le=2_000_000)
    temperature: float | None = Field(None, ge=0, le=2)
    enabled: bool = False

    @field_validator("provider")
    @classmethod
    def _provider_whitelist(cls, v: str) -> str:
        allowed = {"deepseek", "glm", "zhipu", "qwen", "custom"}
        v = (v or "").strip().lower()
        if v not in allowed:
            raise ValueError(f"provider 需为 {sorted(allowed)} 之一（运行期国内模型铁律，接新供应商走代码评审）")
        return v

class IMBotCreateReq(BaseModel):
    provider: str
    name: str
    description: str = ""
    default_role: str = "viewer"
    credentials: dict = {}

class IMBotUpdateReq(BaseModel):
    name: str | None = None
    description: str | None = None
    default_role: str | None = None
    lang: str | None = None
    credentials: dict | None = None

class IMBotUserReq(BaseModel):
    im_user_id: str
    role: str
    user_id: int | None = None   # 批11C：绑定平台账号（管理面通道——平台级 bot 的绑定恢复路径，A-P0-1 修）

class RateLimitOverrideReq(BaseModel):
    """单参数限速覆写（L2）或熔断参数写入（params.circuit_breaker）。

    - api_name+value 非空：覆写（value=null 删除覆写回落预设）
    - circuit_breaker 非空：写熔断参数 {"fail_threshold": int, "reset_timeout": float}
    """
    api_name: str | None = None
    pacer: float | None = None   # 批 73：provider 总闸间隔（params.pacer.min_interval；null=不动，0=关）
    value: float | None = None
    circuit_breaker: dict | None = None

class AccountPermissionReq(BaseModel):
    """account 侧品种权限（D1——account_permission 写侧，权限人工配置）。

    三维 category/exchange/board 集合 + ST 子布尔（仅主板）+ 可转债权限。
    """
    allowed_categories: list[str]
    allowed_exchanges: list[str]
    allowed_boards: list[str]
    is_st_allowed: bool = False
    convertible_allowed: bool = False

class RiskRuleReq(BaseModel):
    name: str
    type: str
    params: str = "{}"
    enabled: bool = True

class PoolReq(BaseModel):
    id: str
    name: str
    category: str = "astock"
    symbolsStr: str = ""
    description: str = ""
