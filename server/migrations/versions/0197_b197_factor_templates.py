"""批197（因子能力化）：factor_def 加模板/只读/归属列，seed 只读预装因子 double_low。

终态：业务因子代码都在 factor_def；本迁移的 seed code 是模板的唯一定义（版本化、可回滚），
运行时源码不再保留同名 @register_factor 实现。user clone 行不在 downgrade 删除范围。

Revision ID: 0197
Revises: 0196
"""
from alembic import op

revision = "0197"
down_revision = "0196"

# 模板代码：沙箱可用（无 import / 无查库），经 ctx.data 门面取点时间数据。
DOUBLE_LOW_CODE = '''def compute(ctx):
    static = ctx.data.get("static_list", scope="self", window=1)
    if not static:
        return None
    terms = static[0].get("terms") or {}
    conv_price = float(terms.get("conv_price") or 0)
    stk = terms.get("stk_code") or ""
    if not conv_price or not stk:
        return None
    rows = ctx.data.get("bar_daily", scope="underlying", window=1,
                        as_of=ctx.bar_ts)
    if not rows:
        return None
    prev = float(rows[-1].get("close") or 0)
    if prev <= 0:
        return None
    parity = 100.0 * prev / conv_price
    premium = (ctx.close / parity - 1) * 100 if parity > 0 else 0.0
    return ctx.close + premium
'''

TEMPLATE = (
    "builtin.double_low", "double_low", "convertible",
    "可转债双低: price + 溢价率×100（预装只读模板，数据经 ctx.data 门面）",
)


def upgrade() -> None:
    op.execute("ALTER TABLE factor_def ADD COLUMN IF NOT EXISTS template_key text")
    op.execute("ALTER TABLE factor_def ADD COLUMN IF NOT EXISTS read_only boolean NOT NULL DEFAULT false")
    op.execute("ALTER TABLE factor_def ADD COLUMN IF NOT EXISTS derived_from text")
    op.execute("ALTER TABLE factor_def ADD COLUMN IF NOT EXISTS owner_user_id text")
    op.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_factor_def_template_key "
               "ON factor_def(template_key) WHERE template_key IS NOT NULL")
    op.execute("""DO $$ BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='fk_factor_def_owner') THEN
            ALTER TABLE factor_def ADD CONSTRAINT fk_factor_def_owner
                FOREIGN KEY (owner_user_id) REFERENCES users(username) ON UPDATE CASCADE;
        END IF;
    END $$""")

    # DB 层只读守卫：应用永不设此 GUC，只有迁移 seed 可临时开
    op.execute("""CREATE OR REPLACE FUNCTION factor_def_readonly_guard() RETURNS trigger AS $$
    BEGIN
        IF OLD.read_only AND coalesce(current_setting('quant.allow_template_write', true), '') <> 'on' THEN
            RAISE EXCEPTION 'factor_def row % is read-only (template)', OLD.name;
        END IF;
        RETURN COALESCE(NEW, OLD);
    END $$ LANGUAGE plpgsql""")
    op.execute("""DO $$ BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname='factor_def_readonly') THEN
            CREATE TRIGGER factor_def_readonly
                BEFORE UPDATE OR DELETE ON factor_def
                FOR EACH ROW EXECUTE FUNCTION factor_def_readonly_guard();
        END IF;
    END $$""")

    key, name, category, description = TEMPLATE
    code_sql = DOUBLE_LOW_CODE.replace("'", "''")
    op.execute("SET LOCAL quant.allow_template_write='on'")
    # name 已有 UNIQUE：同名无 template_key（用户因子）跳过不覆盖；同名异 key 直接失败
    op.execute(f"""DO $$
    BEGIN
        IF EXISTS (SELECT 1 FROM factor_def WHERE name='{name}'
                   AND template_key IS NOT NULL AND template_key <> '{key}') THEN
            RAISE EXCEPTION 'factor name {name} exists with different template_key';
        ELSIF EXISTS (SELECT 1 FROM factor_def WHERE name='{name}' AND template_key IS NULL) THEN
            RAISE NOTICE 'factor name {name} exists as user factor — skip template seed (never overwrite)';
        ELSIF EXISTS (SELECT 1 FROM factor_def WHERE name='{name}') THEN
            UPDATE factor_def SET template_key='{key}', read_only=true, category='{category}',
                description='{description}', code='{code_sql}', params='{{}}'::jsonb,
                needs='{{\"static_list\": 1, \"bar_daily\": 20}}'::jsonb,
                needs_history=0, type='python', updated_at=now()
                WHERE name='{name}';
        ELSE
            INSERT INTO factor_def (name, category, description, code, params,
                                    needs_history, type, needs, template_key, read_only)
                VALUES ('{name}', '{category}', '{description}', '{code_sql}', '{{}}'::jsonb,
                        0, 'python', '{{\"static_list\": 1, \"bar_daily\": 20}}'::jsonb,
                        '{key}', true);
        END IF;
    END $$""")
    op.execute("RESET quant.allow_template_write")


def downgrade() -> None:
    op.execute("SET LOCAL quant.allow_template_write='on'")
    op.execute("DELETE FROM factor_def WHERE template_key IS NOT NULL")
    op.execute("RESET quant.allow_template_write")
    # 列/索引/触发器保留（design §2.1）：回滚只撤模板行，用户克隆与列定义不动；
    # 残留 read_only=false 默认值的列对旧代码无感。
