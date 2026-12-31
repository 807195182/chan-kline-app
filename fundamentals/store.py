"""SQLite 存储层：24 张表 DDL、WAL、只追加触发器、读写连接与写入原语。

写连接仅由 CLI（collect）使用（busy_timeout=3000ms）；API 只用只读连接
（mode=ro + query_only=ON，busy_timeout=300ms），见 §2.2.7。
"""
import hashlib
import json
import os
import sqlite3
import urllib.parse
import uuid
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DB_PATH = os.path.join(BASE_DIR, 'tools', 'fundamentals.db')

_AUDIT = (
    ('source_id', 'TEXT NOT NULL'),
    ('source_record_id', "TEXT NOT NULL DEFAULT ''"),
    ('provider_key', 'TEXT'),
    ('source_endpoint', 'TEXT'),
    ('source_version', 'TEXT'),
    ('fetch_run_id', 'TEXT'),
    ('raw_ref', 'TEXT NOT NULL'),
    ('raw_version', "TEXT NOT NULL DEFAULT ''"),
    ('data_version', 'INTEGER NOT NULL DEFAULT 1'),
    ('normalize_version', 'TEXT'),
    ('fetched_at', 'TEXT'),
    ('is_restated', 'INTEGER NOT NULL DEFAULT 0'),
    ('quality_status', "TEXT NOT NULL DEFAULT 'ok'"),
    ('disclosure_status', 'TEXT'),
    ('rule_version', 'TEXT'),
    ('formula_version', 'TEXT'),
    ('announce_date', 'TEXT'),
    ('announce_date_status', "TEXT NOT NULL DEFAULT 'known'"),
    ('verified_by', 'TEXT'),
    ('verified_at', 'TEXT'),
    ('adopted_id', 'TEXT'),
)


def _audit(exclude=()):
    return ',\n    '.join('"%s" %s' % (n, d) for n, d in _AUDIT if n not in exclude)


def _table(name, cols, pk=None, unique=None):
    parts = [c for c in cols if c.strip()]
    if pk:
        parts.append('PRIMARY KEY (%s)' % ', '.join('"%s"' % c.strip() for c in pk.split(',')))
    if unique:
        parts.append('UNIQUE (%s)' % ', '.join('"%s"' % c.strip() for c in unique.split(',')))
    return 'CREATE TABLE IF NOT EXISTS "%s" (\n    %s\n);' % (name, ',\n    '.join(parts))


ADOPTED_UNIQUE = 'code, dataset, period_key, as_of, adoption_rule_version, chosen_raw_ref'
_ADOPTED_COLS = [
    '"adopted_id" TEXT PRIMARY KEY',
    '"code" TEXT NOT NULL',
    '"dataset" TEXT NOT NULL',
    '"period_key" TEXT NOT NULL',
    '"as_of" TEXT NOT NULL',
    '"adoption_rule_version" TEXT NOT NULL',
    '"chosen_raw_ref" TEXT NOT NULL',
    '"chosen_fact_pk" TEXT',
    '"candidate_raw_refs_json" TEXT',
    '"authority_ref" TEXT',
    '"adoption_basis" TEXT NOT NULL',
    '"confidence" REAL',
    '"status" TEXT NOT NULL',
    '"adopted_by" TEXT',
    '"adopted_at" TEXT NOT NULL',
    '"announce_date" TEXT',
    '"valid_from" TEXT',
    '"valid_to" TEXT',
]

SCHEMA = '\n'.join([
    # 1 raw_records：原始落地，只追加
    _table('raw_records', [
        '"raw_id" TEXT PRIMARY KEY',
        '"source_id" TEXT NOT NULL',
        '"provider_key" TEXT NOT NULL',
        '"dataset" TEXT NOT NULL',
        '"code" TEXT',
        '"period_key" TEXT',
        '"source_record_id" TEXT NOT NULL DEFAULT \'\'',
        '"source_record_id_basis" TEXT NOT NULL DEFAULT \'vendor\'',
        '"raw_version" TEXT NOT NULL DEFAULT \'\'',
        '"content_hash" TEXT NOT NULL',
        '"raw_json" TEXT NOT NULL',
        '"fetch_run_id" TEXT',
        '"endpoint" TEXT',
        '"params_json" TEXT',
        '"http_status" INTEGER',
        '"fetched_at" TEXT NOT NULL',
        '"announce_date" TEXT',
        '"announce_date_status" TEXT NOT NULL DEFAULT \'known\'',
        '"announce_date_missing_reason" TEXT',
        '"announce_date_source_attempted" TEXT',
        '"parse_status" TEXT NOT NULL DEFAULT \'parsed\'',
        '"normalize_version" TEXT',
        '"quality_status" TEXT NOT NULL DEFAULT \'ok\'',
    ], unique='source_id, provider_key, dataset, code, period_key, source_record_id, raw_version, content_hash'),
    # 2 companies：实体身份表
    _table('companies', [
        '"code" TEXT PRIMARY KEY',
        '"name" TEXT',
        '"market" TEXT',
        '"exchange" TEXT',
        '"list_date" TEXT',
        '"delist_date" TEXT',
        '"is_ah" INTEGER',
    ]),
    # 3 company_profiles：来源事实表
    _table('company_profiles', [
        '"code" TEXT NOT NULL',
        '"stat_date" TEXT NOT NULL',
        '"name_as_reported" TEXT',
        '"industry" TEXT',
        '"industry_bk" TEXT',
        '"share_total" REAL',
        '"share_float" REAL',
        '"accounting_standard" TEXT',
        '"currency" TEXT',
        _audit(),
    ], pk='code, source_id, source_record_id, raw_version, raw_ref, stat_date, data_version, normalize_version'),
    # 4 financial_reports：标准化记录
    _table('financial_reports', [
        '"code" TEXT NOT NULL',
        '"report_period" TEXT NOT NULL',
        '"report_type" TEXT NOT NULL',
        '"statement_type" TEXT NOT NULL',
        '"currency" TEXT',
        '"update_date" TEXT',
        '"items_json" TEXT NOT NULL',
        _audit(),
    ], pk='code, report_period, report_type, statement_type, source_id, source_record_id, raw_version, raw_ref, data_version, normalize_version'),
    # 5 financial_metrics：标准化记录
    _table('financial_metrics', [
        '"code" TEXT NOT NULL',
        '"period" TEXT NOT NULL',
        '"metric_key" TEXT NOT NULL',
        '"as_of" TEXT NOT NULL',
        '"value" REAL',
        '"unit" TEXT',
        '"input_refs" TEXT',
        '"formula" TEXT',
        _audit(),
    ], pk='code, period, metric_key, as_of, source_id, source_record_id, raw_version, raw_ref, data_version, normalize_version, formula_version'),
    # 6 financial_risks：标准化记录
    _table('financial_risks', [
        '"id" INTEGER PRIMARY KEY AUTOINCREMENT',
        '"code" TEXT NOT NULL',
        '"rule_id" TEXT NOT NULL',
        '"rule_version" TEXT NOT NULL',
        '"period" TEXT NOT NULL',
        '"level" TEXT NOT NULL',
        '"trigger_reason" TEXT',
        '"evidence_json" TEXT',
        '"event_date" TEXT',
        '"detected_at" TEXT NOT NULL',
        _audit(('rule_version')),
    ], unique='code, rule_id, rule_version, period, source_id, source_record_id, raw_ref, detected_at'),
    # 7 shareholder_counts：标准化记录
    _table('shareholder_counts', [
        '"code" TEXT NOT NULL',
        '"stat_date" TEXT NOT NULL',
        '"holder_count" INTEGER',
        '"avg_shares" REAL',
        '"avg_mkt_value" REAL',
        '"mkt_value_date" TEXT',
        '"mkt_value_basis" TEXT',
        '"total_shares" REAL',
        '"share_change_reason" TEXT',
        _audit(),
    ], pk='code, stat_date, source_id, source_record_id, raw_version, raw_ref, data_version, normalize_version'),
    # 8 shareholders：身份主数据
    _table('shareholders', [
        '"holder_id" TEXT PRIMARY KEY',
        '"current_name" TEXT',
        '"holder_type" TEXT',
        '"id_basis" TEXT',
        '"confidence" REAL',
        '"manual_review" INTEGER NOT NULL DEFAULT 0',
        '"source_refs_json" TEXT',
        '"first_seen" TEXT',
        '"last_seen" TEXT',
    ]),
    # 9 shareholder_holdings：标准化记录
    _table('shareholder_holdings', [
        '"code" TEXT NOT NULL',
        '"holder_id" TEXT NOT NULL',
        '"report_period" TEXT NOT NULL',
        '"shares" REAL',
        '"ratio" REAL',
        '"rank" INTEGER',
        '"holding_change" REAL',
        '"classify" TEXT',
        '"name_as_reported" TEXT',
        _audit(),
    ], pk='code, holder_id, report_period, source_id, source_record_id, raw_version, raw_ref, data_version, normalize_version'),
    # 10 institutional_holdings：标准化记录
    _table('institutional_holdings', [
        '"code" TEXT NOT NULL',
        '"holder_id" TEXT NOT NULL',
        '"inst_type" TEXT NOT NULL',
        '"report_period" TEXT NOT NULL',
        '"shares" REAL',
        '"ratio" REAL',
        '"fund_count" INTEGER',
        '"disclosure_scope" TEXT',
        _audit(),
    ], pk='code, holder_id, inst_type, report_period, source_id, source_record_id, raw_version, raw_ref, data_version, normalize_version'),
    # 11 shareholder_transactions：标准化记录
    _table('shareholder_transactions', [
        '"id" INTEGER PRIMARY KEY AUTOINCREMENT',
        '"code" TEXT NOT NULL',
        '"holder_id" TEXT',
        '"person_name" TEXT NOT NULL DEFAULT \'\'',
        '"role" TEXT',
        '"event_date" TEXT NOT NULL',
        '"event_type" TEXT NOT NULL',
        '"plan_status" TEXT',
        '"shares" REAL NOT NULL',
        '"price" REAL',
        '"currency" TEXT',
        _audit(),
    ], unique='code, source_id, source_record_id, raw_ref, event_date, person_name, event_type, shares'),
    # 12 equity_pledges：标准化记录
    _table('equity_pledges', [
        '"code" TEXT NOT NULL',
        '"holder_id" TEXT NOT NULL',
        '"stat_date" TEXT NOT NULL',
        '"pledge_shares" REAL',
        '"pledge_ratio" REAL',
        '"denominator_basis" TEXT',
        '"new_pledge" REAL',
        '"released_pledge" REAL',
        _audit(),
    ], pk='code, holder_id, stat_date, source_id, source_record_id, raw_version, raw_ref, data_version, normalize_version'),
    # 13 equity_freezes：标准化记录
    _table('equity_freezes', [
        '"id" INTEGER PRIMARY KEY AUTOINCREMENT',
        '"code" TEXT NOT NULL',
        '"holder_id" TEXT NOT NULL',
        '"start_date" TEXT NOT NULL',
        '"freeze_shares" REAL NOT NULL',
        '"ratio" REAL',
        '"reason" TEXT',
        '"end_date" TEXT',
        _audit(),
    ], unique='code, source_id, source_record_id, raw_ref, holder_id, start_date, freeze_shares'),
    # 14 share_unlocks：标准化记录
    _table('share_unlocks', [
        '"id" INTEGER PRIMARY KEY AUTOINCREMENT',
        '"code" TEXT NOT NULL',
        '"unlock_date" TEXT NOT NULL',
        '"unlock_type" TEXT NOT NULL',
        '"shares" REAL NOT NULL',
        '"actual_list_date" TEXT',
        '"actual_unlock_shares" REAL',
        '"ratio_total" REAL',
        '"ratio_float" REAL',
        '"holder_type" TEXT',
        _audit(),
    ], unique='code, source_id, source_record_id, raw_ref, unlock_date, unlock_type, shares'),
    # 15 industry_metrics：标准化记录
    _table('industry_metrics', [
        '"industry_code" TEXT NOT NULL',
        '"period" TEXT NOT NULL',
        '"metric_key" TEXT NOT NULL',
        '"as_of" TEXT NOT NULL',
        '"industry_name" TEXT',
        '"sample_size" INTEGER',
        '"median" REAL',
        '"mean" REAL',
        '"percentile_rank" REAL',
        '"currency" TEXT',
        _audit(),
    ], pk='industry_code, period, metric_key, as_of, source_id, source_record_id, raw_version, raw_ref, normalize_version, data_version'),
    # 16 earnings_forecasts：模型产出，只追加
    _table('earnings_forecasts', [
        '"code" TEXT NOT NULL',
        '"forecast_year" INTEGER NOT NULL',
        '"scenario" TEXT NOT NULL',
        '"model_version" TEXT NOT NULL',
        '"param_set_version" TEXT NOT NULL',
        '"source_id" TEXT NOT NULL',
        '"created_at" TEXT NOT NULL',
        '"revenue" REAL',
        '"gross_margin" REAL',
        '"net_profit" REAL',
        '"eps" REAL',
        '"ocf" REAL',
        '"fcf" REAL',
        '"assumptions_json" TEXT',
        '"input_refs_json" TEXT',
        '"is_model" INTEGER NOT NULL DEFAULT 1',
    ], pk='code, forecast_year, scenario, model_version, param_set_version, source_id, created_at'),
    # 17 valuation_results：模型产出，只追加
    _table('valuation_results', [
        '"code" TEXT NOT NULL',
        '"model" TEXT NOT NULL',
        '"scenario" TEXT NOT NULL',
        '"as_of" TEXT NOT NULL',
        '"model_version" TEXT NOT NULL',
        '"param_set_version" TEXT NOT NULL',
        '"source_id" TEXT NOT NULL',
        '"created_at" TEXT NOT NULL',
        '"value_low" REAL',
        '"value_mid" REAL',
        '"value_high" REAL',
        '"current_market_cap" REAL',
        '"sensitivity_json" TEXT',
        '"assumptions_json" TEXT',
        '"input_refs_json" TEXT',
        '"model_applicability" TEXT',
    ], pk='code, model, scenario, as_of, model_version, param_set_version, source_id, created_at'),
    # 18 fundamental_scores：模型产出，只追加
    _table('fundamental_scores', [
        '"code" TEXT NOT NULL',
        '"as_of" TEXT NOT NULL',
        '"rule_version" TEXT NOT NULL',
        '"coverage_rule_version" TEXT NOT NULL',
        '"input_hash" TEXT NOT NULL',
        '"created_at" TEXT NOT NULL',
        '"module_scores_json" TEXT',
        '"weights_json" TEXT',
        '"raw_indicators_json" TEXT',
        '"data_quality_json" TEXT',
        '"data_coverage_json" TEXT',
        '"source_ids_json" TEXT',
        '"total_score" REAL',
    ], pk='code, as_of, rule_version, coverage_rule_version, input_hash, created_at'),
    # 19 source_registry：数据源注册表，每源仅登记一次
    _table('source_registry', [
        '"source_id" TEXT PRIMARY KEY',
        '"provider_key" TEXT NOT NULL',
        '"source_name" TEXT',
        '"dataset" TEXT',
        '"endpoint" TEXT',
        '"source_version" TEXT',
        '"enabled" INTEGER NOT NULL DEFAULT 1',
        '"priority" INTEGER NOT NULL DEFAULT 4',
        '"rate_limit_json" TEXT',
        '"params_default_json" TEXT',
        '"notes" TEXT',
        '"registered_at" TEXT NOT NULL',
        '"updated_at" TEXT NOT NULL',
    ]),
    # 20 source_fetch_runs：抓取运行日志，每次抓取追加一条
    _table('source_fetch_runs', [
        '"run_id" TEXT PRIMARY KEY',
        '"source_id" TEXT NOT NULL REFERENCES source_registry(source_id)',
        '"provider_key" TEXT',
        '"dataset" TEXT',
        '"endpoint" TEXT',
        '"params_json" TEXT',
        '"started_at" TEXT',
        '"fetched_at" TEXT NOT NULL',
        '"finished_at" TEXT',
        '"http_status" INTEGER',
        '"row_count" INTEGER',
        '"field_coverage" REAL',
        '"raw_ids_json" TEXT',
        '"error" TEXT',
        '"quality_status" TEXT NOT NULL DEFAULT \'ok\'',
        '"disclosure_status" TEXT',
    ]),
    # 21 adopted_records：核验采用记录，只追加（同一业务键下不同 chosen_raw_ref 追加新行）
    _table('adopted_records', _ADOPTED_COLS, unique=ADOPTED_UNIQUE),
    # 22 analysis_snapshots
    _table('analysis_snapshots', [
        '"snapshot_id" TEXT PRIMARY KEY',
        '"code" TEXT NOT NULL',
        '"as_of" TEXT NOT NULL',
        '"query_mode" TEXT NOT NULL',
        '"input_hash" TEXT NOT NULL',
        '"source_ids_json" TEXT',
        '"adopted_ids_json" TEXT',
        '"rule_version" TEXT',
        '"coverage_rule_version" TEXT',
        '"result_json" TEXT',
        '"result_hash" TEXT',
        '"created_at" TEXT NOT NULL',
    ], unique='code, as_of, query_mode, input_hash'),
    # 23 shareholder_identity_links：身份合并证据，只追加
    _table('shareholder_identity_links', [
        '"link_id" TEXT PRIMARY KEY',
        '"from_holder_id" TEXT NOT NULL',
        '"to_holder_id" TEXT NOT NULL',
        '"basis" TEXT NOT NULL',
        '"evidence_hash" TEXT NOT NULL',
        '"version" INTEGER NOT NULL DEFAULT 1',
        '"confidence" REAL',
        '"match_features_json" TEXT',
        '"evidence_json" TEXT',
        '"authority_ref" TEXT',
        '"decided_by" TEXT',
        '"decided_at" TEXT',
        '"status" TEXT NOT NULL DEFAULT \'auto\'',
    ], unique='from_holder_id, to_holder_id, basis, evidence_hash, version'),
    # 24 source_conflicts：多源冲突台账，只追加
    _table('source_conflicts', [
        '"conflict_id" TEXT PRIMARY KEY',
        '"code" TEXT',
        '"dataset" TEXT NOT NULL',
        '"period_key" TEXT',
        '"raw_id_a" TEXT',
        '"raw_id_b" TEXT',
        '"provider_a" TEXT',
        '"provider_b" TEXT',
        '"source_id_a" TEXT',
        '"source_id_b" TEXT',
        '"source_record_id_a" TEXT',
        '"source_record_id_b" TEXT',
        '"field_diffs_json" TEXT',
        '"conflict_type" TEXT NOT NULL',
        '"resolution_status" TEXT NOT NULL DEFAULT \'open\'',
        '"authority_ref" TEXT',
        '"adopted_id" TEXT',
        '"verified_by" TEXT',
        '"verified_at" TEXT',
        '"created_at" TEXT NOT NULL',
    ]),
    # 索引（§4）
    'CREATE INDEX IF NOT EXISTS idx_raw_code_announce ON raw_records(code, announce_date);',
    'CREATE INDEX IF NOT EXISTS idx_raw_fetch_run ON raw_records(fetch_run_id);',
])

INDEXES = '\n'.join([
    'CREATE INDEX IF NOT EXISTS idx_company_profiles_ann ON company_profiles(code, announce_date);',
    'CREATE INDEX IF NOT EXISTS idx_fr_code_announce ON financial_reports(code, announce_date);',
    'CREATE INDEX IF NOT EXISTS idx_fr_period ON financial_reports(code, report_period, source_id);',
    'CREATE INDEX IF NOT EXISTS idx_fr_raw_ref ON financial_reports(raw_ref);',
    'CREATE INDEX IF NOT EXISTS idx_fr_fetch_run ON financial_reports(fetch_run_id);',
    'CREATE INDEX IF NOT EXISTS idx_fm_period ON financial_metrics(code, period, source_id);',
    'CREATE INDEX IF NOT EXISTS idx_fr_risks_ann ON financial_risks(code, announce_date);',
    'CREATE INDEX IF NOT EXISTS idx_sc_stat ON shareholder_counts(code, stat_date, source_id);',
    'CREATE INDEX IF NOT EXISTS idx_sc_ann ON shareholder_counts(code, announce_date);',
    'CREATE INDEX IF NOT EXISTS idx_sh_holder_period ON shareholder_holdings(holder_id, report_period, source_id);',
    'CREATE INDEX IF NOT EXISTS idx_sh_ann ON shareholder_holdings(code, announce_date);',
    'CREATE INDEX IF NOT EXISTS idx_ih_ann ON institutional_holdings(code, announce_date);',
    'CREATE INDEX IF NOT EXISTS idx_st_ann ON shareholder_transactions(code, announce_date);',
    'CREATE INDEX IF NOT EXISTS idx_st_event ON shareholder_transactions(code, event_date);',
    'CREATE INDEX IF NOT EXISTS idx_ep_ann ON equity_pledges(code, announce_date);',
    'CREATE INDEX IF NOT EXISTS idx_ef_ann ON equity_freezes(code, announce_date);',
    'CREATE INDEX IF NOT EXISTS idx_su_ann ON share_unlocks(code, announce_date);',
    'CREATE INDEX IF NOT EXISTS idx_im_period ON industry_metrics(industry_code, period, source_id);',
    'CREATE INDEX IF NOT EXISTS idx_sfr_source_time ON source_fetch_runs(source_id, fetched_at);',
    'CREATE INDEX IF NOT EXISTS idx_adopted_biz ON adopted_records(code, dataset, period_key, as_of);',
    'CREATE INDEX IF NOT EXISTS idx_snapshot_code_mode ON analysis_snapshots(code, as_of, query_mode);',
    'CREATE INDEX IF NOT EXISTS idx_conflict_open ON source_conflicts(code, dataset, period_key, resolution_status);',
])

MUTABLE_TABLES = ('companies', 'shareholders', 'source_registry')
APPEND_ONLY_TABLES = (
    'raw_records', 'source_fetch_runs', 'adopted_records', 'analysis_snapshots', 'financial_reports',
    'company_profiles', 'earnings_forecasts', 'equity_freezes', 'equity_pledges', 'financial_metrics',
    'financial_risks', 'fundamental_scores', 'industry_metrics', 'institutional_holdings', 'share_unlocks',
    'shareholder_counts', 'shareholder_holdings', 'shareholder_identity_links', 'shareholder_transactions',
    'source_conflicts', 'valuation_results',
)

def _append_only_tables(conn):
    names = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    return [n for n in names if n not in MUTABLE_TABLES]


def _pk_columns(conn, t):
    info = conn.execute('PRAGMA table_info("%s")' % t).fetchall()
    return [r[1] for r in sorted((r for r in info if r[5] > 0), key=lambda r: r[5])]


def _unique_indexes(conn, t):
    """返回表的唯一索引列集合（含表级 UNIQUE 与 CREATE UNIQUE INDEX）。"""
    out = []
    for idx in conn.execute('PRAGMA index_list("%s")' % t).fetchall():
        if not idx[2]:
            continue
        cols = [r[2] for r in sorted(conn.execute('PRAGMA index_info("%s")' % idx[1]).fetchall(),
                                     key=lambda r: r[0]) if r[2]]
        if cols:
            out.append((idx[1], cols))
    return out


def _ensure_triggers(conn):
    """除 MUTABLE_TABLES 外的全部表加只追加触发器；BEFORE INSERT 覆盖主键与唯一键，挡住 REPLACE 改写。"""
    for t in _append_only_tables(conn):
        conn.execute('CREATE TRIGGER IF NOT EXISTS trg_%s_no_update BEFORE UPDATE ON "%s" '
                     "BEGIN SELECT RAISE(ABORT, '%s is append-only'); END" % (t, t, t))
        conn.execute('CREATE TRIGGER IF NOT EXISTS trg_%s_no_delete BEFORE DELETE ON "%s" '
                     "BEGIN SELECT RAISE(ABORT, '%s is append-only'); END" % (t, t, t))
        pk = _pk_columns(conn, t)
        if pk:
            cond = ' AND '.join('"%s" IS NEW."%s"' % (c, c) for c in pk)
            conn.execute('CREATE TRIGGER IF NOT EXISTS trg_%s_no_replace BEFORE INSERT ON "%s" '
                         'WHEN EXISTS (SELECT 1 FROM "%s" WHERE %s) BEGIN SELECT RAISE(IGNORE); END'
                         % (t, t, t, cond))
        for i, (_iname, cols) in enumerate(_unique_indexes(conn, t)):
            if set(cols) == set(pk):
                continue
            cond = ' AND '.join('"%s" IS NEW."%s"' % (c, c) for c in cols)
            conn.execute('CREATE TRIGGER IF NOT EXISTS trg_%s_no_replace_u%d BEFORE INSERT ON "%s" '
                         'WHEN EXISTS (SELECT 1 FROM "%s" WHERE %s) BEGIN SELECT RAISE(IGNORE); END'
                         % (t, i, t, t, cond))


def db_path(path=None):
    if path:
        return path
    return os.environ.get('FUND_DB_PATH') or DEFAULT_DB_PATH


def connect(path=None, readonly=False):
    """只读连接：mode=ro + query_only=ON + busy_timeout=300ms；写连接：WAL + 3000ms。"""
    p = db_path(path)
    if readonly:
        if not os.path.exists(p):
            raise sqlite3.OperationalError('database missing: %s' % p)
        uri = 'file:%s?mode=ro' % urllib.parse.quote(p.replace('\\', '/'), safe='/:')
        conn = sqlite3.connect(uri, uri=True, timeout=0.3)
        conn.execute('PRAGMA query_only=ON')
        conn.execute('PRAGMA busy_timeout=300')
    else:
        d = os.path.dirname(os.path.abspath(p))
        if d and not os.path.isdir(d):
            os.makedirs(d, exist_ok=True)
        conn = sqlite3.connect(p, timeout=3.0)
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA busy_timeout=3000')
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('PRAGMA recursive_triggers=ON')
    conn.row_factory = sqlite3.Row
    return conn


_ADOPTED_COLS_LIST = [c.strip().strip('"') for c in (
    'adopted_id, code, dataset, period_key, as_of, adoption_rule_version, chosen_raw_ref, chosen_fact_pk, '
    'candidate_raw_refs_json, authority_ref, adoption_basis, confidence, status, adopted_by, adopted_at, '
    'announce_date, valid_from, valid_to').split(',')]


def _table_exists(conn, name):
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def _recover_adopted_old(conn):
    """启动恢复：上次迁移中断残留 adopted_records_old 时，把历史行补回 adopted_records 并删除残留表。"""
    if not _table_exists(conn, 'adopted_records_old'):
        return False
    if conn.in_transaction:
        conn.commit()
    conn.execute('BEGIN IMMEDIATE')
    try:
        if not _table_exists(conn, 'adopted_records'):
            conn.execute(_table('adopted_records', _ADOPTED_COLS, unique=ADOPTED_UNIQUE))
        collist = ', '.join('"%s"' % c for c in _ADOPTED_COLS_LIST)
        conn.execute('INSERT OR IGNORE INTO adopted_records (%s) SELECT %s FROM adopted_records_old'
                     % (collist, collist))
        conn.execute('DROP TABLE adopted_records_old')
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise


def _migrate_adopted_unique(conn):
    """旧库 adopted_records 唯一键不含 chosen_raw_ref 时重建表（全过程单事务，保留全部历史行）。

    迁移完成后重建索引与触发器；若事务内失败则整体回滚，旧表不受影响。
    """
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='adopted_records'").fetchone()
    if not row or not row['sql']:
        return
    uniq_new = 'UNIQUE (%s)' % ', '.join('"%s"' % c.strip() for c in ADOPTED_UNIQUE.split(','))
    if uniq_new in row['sql']:
        return
    if conn.in_transaction:
        conn.commit()
    conn.execute('BEGIN IMMEDIATE')
    try:
        for trg in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='adopted_records'").fetchall():
            conn.execute('DROP TRIGGER IF EXISTS "%s"' % trg['name'])
        collist = ', '.join('"%s"' % c for c in _ADOPTED_COLS_LIST)
        conn.execute('ALTER TABLE adopted_records RENAME TO adopted_records_old')
        conn.execute(_table('adopted_records', _ADOPTED_COLS, unique=ADOPTED_UNIQUE))
        conn.execute('INSERT INTO adopted_records (%s) SELECT %s FROM adopted_records_old' % (collist, collist))
        conn.execute('DROP TABLE adopted_records_old')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_adopted_biz ON adopted_records(code, dataset, period_key, as_of);')
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def init_db(path=None):
    conn = connect(path, readonly=False)
    conn.executescript(SCHEMA)
    conn.executescript(INDEXES)
    _recover_adopted_old(conn)
    _migrate_adopted_unique(conn)
    conn.executescript(INDEXES)
    _ensure_triggers(conn)
    conn.commit()
    return conn


def now_iso():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def today():
    return datetime.now().strftime('%Y-%m-%d')


def new_id(prefix):
    return '%s_%s' % (prefix, uuid.uuid4().hex[:16])


def content_hash(obj):
    s = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str)
    return hashlib.sha256(s.encode('utf-8')).hexdigest()


def raw_id_for(source_id, dataset, code, period_key, source_record_id, raw_version, chash):
    key = '|'.join([source_id, dataset, code or '', period_key or '', source_record_id or '', raw_version or '', chash])
    return 'raw_' + hashlib.sha256(key.encode('utf-8')).hexdigest()[:24]


def register_source(conn, spec):
    """source_registry 每 source_id 仅登记一次；重复登记不改写已有行。"""
    conn.execute(
        'INSERT OR IGNORE INTO source_registry (source_id, provider_key, source_name, dataset, endpoint, '
        'source_version, enabled, priority, rate_limit_json, params_default_json, notes, registered_at, updated_at) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (spec['source_id'], spec['provider_key'], spec.get('source_name'), spec.get('dataset'),
         spec.get('endpoint'), spec.get('source_version'), int(spec.get('enabled', 1)),
         int(spec.get('priority', 4)), spec.get('rate_limit_json'), spec.get('params_default_json'),
         spec.get('notes'), spec.get('registered_at') or now_iso(), spec.get('registered_at') or now_iso()))


def insert_fetch_run(conn, run):
    conn.execute(
        'INSERT INTO source_fetch_runs (run_id, source_id, provider_key, dataset, endpoint, params_json, '
        'started_at, fetched_at, finished_at, http_status, row_count, field_coverage, raw_ids_json, error, '
        'quality_status, disclosure_status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (run['run_id'], run['source_id'], run.get('provider_key'), run.get('dataset'), run.get('endpoint'),
         run.get('params_json'), run.get('started_at'), run['fetched_at'], run.get('finished_at'),
         run.get('http_status'), run.get('row_count'), run.get('field_coverage'), run.get('raw_ids_json'),
         run.get('error'), run.get('quality_status', 'ok'), run.get('disclosure_status')))


def insert_raw_record(conn, rec):
    """幂等写入 raw_records；同内容命中既有 raw_id 时不新增行（但 fetch_run 仍另行追加）。"""
    exists = conn.execute('SELECT raw_id FROM raw_records WHERE raw_id=?', (rec['raw_id'],)).fetchone()
    if exists:
        return exists['raw_id'], False
    cur = conn.execute(
        'INSERT OR IGNORE INTO raw_records (raw_id, source_id, provider_key, dataset, code, period_key, '
        'source_record_id, source_record_id_basis, raw_version, content_hash, raw_json, fetch_run_id, endpoint, '
        'params_json, http_status, fetched_at, announce_date, announce_date_status, announce_date_missing_reason, '
        'announce_date_source_attempted, parse_status, normalize_version, quality_status) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (rec['raw_id'], rec['source_id'], rec['provider_key'], rec['dataset'], rec.get('code'),
         rec.get('period_key'), rec.get('source_record_id', ''), rec.get('source_record_id_basis', 'vendor'),
         rec.get('raw_version', ''), rec['content_hash'], rec['raw_json'], rec.get('fetch_run_id'),
         rec.get('endpoint'), rec.get('params_json'), rec.get('http_status'), rec['fetched_at'],
         rec.get('announce_date'), rec.get('announce_date_status', 'known'),
         rec.get('announce_date_missing_reason'), rec.get('announce_date_source_attempted'),
         rec.get('parse_status', 'parsed'), rec.get('normalize_version'),
         rec.get('quality_status', 'ok')))
    if cur.rowcount:
        return rec['raw_id'], True
    row = conn.execute('SELECT raw_id FROM raw_records WHERE raw_id=?', (rec['raw_id'],)).fetchone()
    return (row['raw_id'] if row else rec['raw_id']), False


def insert_adopted(conn, rec):
    """追加式采用指针；同业务键且同 chosen_raw_ref 才幂等忽略，同日换值/换来源追加新采用记录。"""
    old = conn.execute(
        'SELECT adopted_id FROM adopted_records WHERE code=? AND dataset=? AND period_key=? AND as_of=? '
        'AND adoption_rule_version=? AND chosen_raw_ref=?',
        (rec['code'], rec['dataset'], rec['period_key'], rec['as_of'], rec['adoption_rule_version'],
         rec['chosen_raw_ref'])).fetchone()
    if old:
        return old['adopted_id'], False
    conn.execute(
        'INSERT INTO adopted_records (adopted_id, code, dataset, period_key, as_of, adoption_rule_version, '
        'chosen_raw_ref, chosen_fact_pk, candidate_raw_refs_json, authority_ref, adoption_basis, confidence, '
        'status, adopted_by, adopted_at, announce_date, valid_from, valid_to) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (rec['adopted_id'], rec['code'], rec['dataset'], rec['period_key'], rec['as_of'],
         rec['adoption_rule_version'], rec['chosen_raw_ref'], rec.get('chosen_fact_pk'),
         rec.get('candidate_raw_refs_json'), rec.get('authority_ref'), rec['adoption_basis'],
         rec.get('confidence'), rec['status'], rec.get('adopted_by'), rec['adopted_at'],
         rec.get('announce_date'), rec.get('valid_from'), rec.get('valid_to')))
    return rec['adopted_id'], True


_CONFLICT_KEY_SQL = ("code IS ? AND dataset=? AND period_key IS ? AND raw_id_a IS ? AND raw_id_b IS ? "
                     "AND conflict_type=?")


def _conflict_key(rec):
    return (rec.get('code'), rec['dataset'], rec.get('period_key'), rec.get('raw_id_a'), rec.get('raw_id_b'),
            rec['conflict_type'])


def latest_conflicts(conn, code=None, dataset=None, period_key=None, resolution_status=None):
    """每个冲突键只取最新一条（按 created_at, rowid），可按 code/dataset/period/状态过滤。"""
    sql = ('SELECT c.* FROM source_conflicts c WHERE NOT EXISTS ('
           'SELECT 1 FROM source_conflicts n WHERE n.code IS c.code AND n.dataset=c.dataset '
           'AND n.period_key IS c.period_key AND n.raw_id_a IS c.raw_id_a AND n.raw_id_b IS c.raw_id_b '
           'AND n.conflict_type=c.conflict_type AND (n.created_at > c.created_at '
           'OR (n.created_at = c.created_at AND n.rowid > c.rowid)))')
    params = []
    if code is not None:
        sql += ' AND c.code=?'
        params.append(code)
    if dataset is not None:
        sql += ' AND c.dataset=?'
        params.append(dataset)
    if period_key is not None:
        sql += ' AND c.period_key=?'
        params.append(period_key)
    if resolution_status is not None:
        sql += ' AND c.resolution_status=?'
        params.append(resolution_status)
    sql += ' ORDER BY c.created_at, c.rowid'
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def record_conflict(conn, rec, explicit=False):
    """写入多源冲突台账（只追加）。返回 conflict_id。

    - 同冲突键同处置状态且差异未变：幂等返回既有行；
    - 自动写入 open 时，若该冲突最新已处置且 raw_id 对与差异内容均未变，不重开（返回已处置行）；
      差异变化才追加新的 open 行；
    - explicit=True（人工 CLI 显式改回 open）始终允许追加。
    """
    key = _conflict_key(rec)
    old = conn.execute(
        'SELECT conflict_id, resolution_status, field_diffs_json FROM source_conflicts WHERE ' + _CONFLICT_KEY_SQL +
        ' ORDER BY created_at DESC, rowid DESC LIMIT 1', key).fetchone()
    status = rec.get('resolution_status', 'open')
    diffs = rec.get('field_diffs_json') or ''
    if old:
        old_diffs = old['field_diffs_json'] or ''
        if old['resolution_status'] == status and (status != 'open' or old_diffs == diffs):
            return old['conflict_id']
        if (not explicit) and status == 'open' and old['resolution_status'] != 'open' and old_diffs == diffs:
            return old['conflict_id']
    cid = new_id('conf')
    conn.execute(
        'INSERT INTO source_conflicts (conflict_id, code, dataset, period_key, raw_id_a, raw_id_b, provider_a, '
        'provider_b, source_id_a, source_id_b, source_record_id_a, source_record_id_b, field_diffs_json, '
        'conflict_type, resolution_status, authority_ref, adopted_id, verified_by, verified_at, created_at) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (cid, rec.get('code'), rec['dataset'], rec.get('period_key'), rec.get('raw_id_a'), rec.get('raw_id_b'),
         rec.get('provider_a'), rec.get('provider_b'), rec.get('source_id_a'), rec.get('source_id_b'),
         rec.get('source_record_id_a'), rec.get('source_record_id_b'), rec.get('field_diffs_json'),
         rec['conflict_type'], status, rec.get('authority_ref'),
         rec.get('adopted_id'), rec.get('verified_by'), rec.get('verified_at'), now_iso()))
    return cid


def resolve_conflict(conn, conflict_id, resolution_status, authority_ref=None, adopted_id=None,
                     verified_by=None, verified_at=None):
    """冲突处置：按 conflict_id 复制原冲突并追加一条带新 resolution_status 的台账行。"""
    if resolution_status not in ('open', 'manual_confirmed', 'resolved_by_authority'):
        raise ValueError('resolution_status 非法：%s' % resolution_status)
    old = conn.execute('SELECT * FROM source_conflicts WHERE conflict_id=?', (conflict_id,)).fetchone()
    if not old:
        raise ValueError('conflict_id 不存在：%s' % conflict_id)
    d = dict(old)
    return record_conflict(conn, {
        'code': d.get('code'), 'dataset': d['dataset'], 'period_key': d.get('period_key'),
        'raw_id_a': d.get('raw_id_a'), 'raw_id_b': d.get('raw_id_b'), 'provider_a': d.get('provider_a'),
        'provider_b': d.get('provider_b'), 'source_id_a': d.get('source_id_a'), 'source_id_b': d.get('source_id_b'),
        'source_record_id_a': d.get('source_record_id_a'), 'source_record_id_b': d.get('source_record_id_b'),
        'field_diffs_json': d.get('field_diffs_json'), 'conflict_type': d['conflict_type'],
        'resolution_status': resolution_status, 'authority_ref': authority_ref or d.get('authority_ref'),
        'adopted_id': adopted_id or d.get('adopted_id'), 'verified_by': verified_by or d.get('verified_by'),
        'verified_at': verified_at or now_iso(),
    }, explicit=True)
