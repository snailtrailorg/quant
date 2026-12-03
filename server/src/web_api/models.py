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
    signal_trigger: str = "pre_open"
    intent_ttl_min: int = 240
    # 批203 通用多周期（前端实际写入这两字段）
    freqs: list = []
    subscribes_tick: bool = False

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
    message: str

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

class DataSourceReq(BaseModel):
    """数据源行（批 83a 拆表：/api/data-sources 端点族——原 InterfaceReq 揉合形态退役）。

    - capabilities=启用子集（写侧 ⊆ 代码能力 且 ⊆ 数据域能力集 hist_quote/ref_data/inst_event）
    - market=MARKETS 注册表键；provider∈PROVIDER_MARKET 时须一致
    - **无 exchanges/account_key**（数据源侧无此语义——合表两列随交易侧迁 trading_account）
    - params 接受 JSON 字符串或对象（旧端点字符串惯例/新端点对象皆可）
    - credentials 空=创建无凭证/更新不改（三段语义对齐旧两族端点）
    """
    name: str
    provider: str
    market: str
    credentials: str = ""
    params: str | dict | None = None
    capabilities: list[str]
    enabled: bool = True

class TradingAccountReq(BaseModel):
    """交易账号行（批 83a 拆表：/api/trading-accounts 端点族）。

    - capabilities=启用子集（写侧 ⊆ 代码能力 且 ⊆ 交易域能力集 rt_quote/trading）
    - exchanges=None 即注册表该市场全所（包含式；excluded 机制退役）
    - account_key=D2 语义键（资金账号），UNIQUE(provider, account_key)
    - 其余同 DataSourceReq（params 双形态 / credentials 三段语义）
    """
    name: str
    provider: str
    market: str
    exchanges: list[str] | None = None
    account_key: str | None = None   # D2：语义键（资金账号），UNIQUE(provider,account_key)
    credentials: str = ""
    params: str | dict | None = None
    capabilities: list[str]
    enabled: bool = True

class InterfaceReorderReq(BaseModel):
    """表内拖拽重排（批 83a：单表单序列——ids=该表全部行 id 全量有序数组）。

    原「单列表全局单序列」随拆表退役（两表各一条 position 序列，互不干扰）。
    """
    ids: list[int]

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
