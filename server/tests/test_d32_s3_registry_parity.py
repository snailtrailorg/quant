'''批195 P7 §2：CapabilityDecl 类型 + 4 旧注册点一致性 parity（只测现状，不改行为）。'''
from __future__ import annotations


def test_capability_decl_pure():
    from src.quant_common.capability import CapabilityDecl
    d = CapabilityDecl(kind='hist_quote', scope='astock', sub_kinds=('stock',))
    assert d.kind == 'hist_quote' and d.scope == 'astock' and d.sub_kinds == ('stock',)
    assert CapabilityDecl(kind='ref_data').sub_kinds == ()


def test_registry_parity_data_providers():
    '''4 旧注册点中数据源 provider 集必须一致（漂移即红）。'''
    from src.data_platform.data_source import _REGISTRY as DS
    from src.data_platform.interfaces.base import _PROVIDER_MODULES
    from src.quant_common.markets import NON_DATA_PROVIDERS, PROVIDER_MARKET
    ds = set(DS)
    # 每个数据源 provider 必在 markets 词表且归属明确
    for p in ds:
        assert p in PROVIDER_MARKET, f'数据源 {p} 不在 PROVIDER_MARKET'
    # 数据源 provider ⊆ 接口 provider 模块名单（配置面可达）
    assert ds <= set(_PROVIDER_MODULES), f'数据源 {ds - set(_PROVIDER_MODULES)} 不在 _PROVIDER_MODULES'
    # 数据源 provider 不应是交易通道（NON_DATA_PROVIDERS）
    assert not (ds & set(NON_DATA_PROVIDERS)), f'数据源与交易通道重叠: {ds & set(NON_DATA_PROVIDERS)}'
