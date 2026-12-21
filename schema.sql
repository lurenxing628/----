-- 本文件由 python -m tools.generate_schema_sql --write 生成：手写源是 core/infrastructure 的 DDL 模块，请勿手改。
-- 校验：python -m tools.generate_schema_sql --check。
PRAGMA foreign_keys = ON;
CREATE TABLE SchemaVersion (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    version     INTEGER NOT NULL,
    updated_at  DATETIME DEFAULT CURRENT_TIMESTAMP
);
INSERT INTO SchemaVersion (id, version) VALUES (1, 56);
CREATE TABLE Operators (
    operator_id     TEXT PRIMARY KEY NOT NULL CHECK(typeof(operator_id) = 'text' AND length(operator_id) > 0 AND instr(operator_id, char(0)) = 0 AND trim(operator_id, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288)) = operator_id),
    name            TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'inactive')),
    max_concurrent_machines INTEGER NOT NULL DEFAULT 1 CHECK(typeof(max_concurrent_machines) = 'integer' AND max_concurrent_machines BETWEEN 1 AND 16),
    remark          TEXT,
    created_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at      DATETIME DEFAULT CURRENT_TIMESTAMP
, team_id TEXT);
CREATE TABLE OpTypes (
    op_type_id      TEXT PRIMARY KEY NOT NULL CHECK(typeof(op_type_id) = 'text' AND length(op_type_id) > 0 AND instr(op_type_id, char(0)) = 0 AND trim(op_type_id, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288)) = op_type_id),
    name            TEXT NOT NULL UNIQUE,
    category        TEXT NOT NULL DEFAULT 'internal' CHECK(category IN ('internal', 'external', 'both')),
    remark          TEXT,
    created_at      DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE Machines (
    machine_id      TEXT PRIMARY KEY NOT NULL CHECK(typeof(machine_id) = 'text' AND length(machine_id) > 0 AND instr(machine_id, char(0)) = 0 AND trim(machine_id, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288)) = machine_id),
    name            TEXT NOT NULL,
    category        TEXT,                       -- 设备类别（用于“按类别停机/筛选”等）；能做的工种只存在 MachineOpTypes
    status          TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'inactive', 'maintain')),
    remark          TEXT,
    created_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at      DATETIME DEFAULT CURRENT_TIMESTAMP, team_id TEXT
);
CREATE TABLE MachineDowntimes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    machine_id      TEXT NOT NULL,
    scope_type      TEXT NOT NULL DEFAULT 'machine' CHECK(scope_type IN ('machine', 'category', 'all')),  -- 当前实现会展开为“按设备逐条写入”
    scope_value     TEXT,                        -- scope 的取值：machine_id / category / '*'（可空）
    start_time      DATETIME NOT NULL,           -- 展示文本；起止的唯一事实是 start_us/end_us
    end_time        DATETIME NOT NULL,
    start_us        INTEGER NOT NULL CHECK(typeof(start_us) = 'integer' AND start_us BETWEEN -62135596800000000 AND 253402300799999999),
    end_us          INTEGER NOT NULL CHECK(typeof(end_us) = 'integer' AND end_us BETWEEN -62135596800000000 AND 253402300799999999),
    reason_code     TEXT NOT NULL CHECK(reason_code IN ('maintenance', 'breakdown', 'power', 'tooling', 'other')),
    reason_detail   TEXT,                       -- 原因备注
    status          TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'cancelled')),
    created_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
    CHECK (start_us < end_us),
    FOREIGN KEY (machine_id) REFERENCES Machines(machine_id)
);
CREATE INDEX idx_machine_downtimes_machine_time ON MachineDowntimes(machine_id, start_us, end_us);
CREATE TABLE OperatorMachine (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    operator_id     TEXT NOT NULL,
    machine_id      TEXT NOT NULL,
    skill_level     TEXT NOT NULL DEFAULT 'normal' CHECK(skill_level IN ('beginner', 'normal', 'expert')),
    is_primary      TEXT NOT NULL DEFAULT 'no' CHECK(is_primary IN ('yes', 'no')),
    created_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (operator_id) REFERENCES Operators(operator_id),
    FOREIGN KEY (machine_id) REFERENCES Machines(machine_id),
    UNIQUE (operator_id, machine_id)
);
CREATE TABLE OperatorSkill (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    operator_id     TEXT NOT NULL,
    op_type_id      TEXT NOT NULL,
    skill_level     TEXT NOT NULL DEFAULT 'normal' CHECK(skill_level IN ('beginner', 'normal', 'expert')),
    is_primary      TEXT NOT NULL DEFAULT 'no' CHECK(is_primary IN ('yes', 'no')),
    created_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (operator_id) REFERENCES Operators(operator_id) ON DELETE CASCADE,
    FOREIGN KEY (op_type_id) REFERENCES OpTypes(op_type_id),
    UNIQUE (operator_id, op_type_id)
);
CREATE INDEX idx_operators_status ON Operators(status);
CREATE INDEX idx_operator_machine_machine ON OperatorMachine(machine_id);
CREATE TABLE Suppliers (
    supplier_id     TEXT PRIMARY KEY NOT NULL CHECK(typeof(supplier_id) = 'text' AND length(supplier_id) > 0 AND instr(supplier_id, char(0)) = 0 AND trim(supplier_id, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288)) = supplier_id),
    name            TEXT NOT NULL,
    default_ext_us  INTEGER NOT NULL DEFAULT 86400000000 CHECK(typeof(default_ext_us) = 'integer' AND default_ext_us BETWEEN 1 AND 3153600000000000),
    status          TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'inactive')),
    remark          TEXT,
    created_at      DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE Parts (
    part_no             TEXT PRIMARY KEY NOT NULL CHECK(typeof(part_no) = 'text' AND length(part_no) > 0 AND instr(part_no, char(0)) = 0 AND trim(part_no, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288)) = part_no),
    part_name           TEXT NOT NULL,
    route_raw           TEXT,
    route_parsed        TEXT NOT NULL DEFAULT 'no' CHECK(route_parsed IN ('yes', 'no')),
    remark              TEXT,
    route_confirmed_at  TEXT CHECK (route_confirmed_at IS NULL OR (typeof(route_confirmed_at) = 'text' AND length(route_confirmed_at) > 0)),
    source_confirmed_at TEXT CHECK (source_confirmed_at IS NULL OR (typeof(source_confirmed_at) = 'text' AND length(source_confirmed_at) > 0)),
    hours_confirmed_at  TEXT CHECK (hours_confirmed_at IS NULL OR (typeof(hours_confirmed_at) = 'text' AND length(hours_confirmed_at) > 0)),
    created_at          DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at          DATETIME DEFAULT CURRENT_TIMESTAMP,
    CHECK (source_confirmed_at IS NULL OR route_confirmed_at IS NOT NULL),
    CHECK (hours_confirmed_at IS NULL OR source_confirmed_at IS NOT NULL)
);
CREATE TABLE PartOperations (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    part_no             TEXT NOT NULL,
    seq                 INTEGER NOT NULL CHECK(typeof(seq) = 'integer' AND seq BETWEEN 1 AND 9007199254740991),
    op_type_id          TEXT,
    op_type_name        TEXT NOT NULL CHECK(typeof(op_type_name) = 'text' AND instr(op_type_name, char(0)) = 0 AND length(trim(op_type_name, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288))) > 0),
    source              TEXT DEFAULT 'internal' CHECK(source IS NULL OR source IN ('internal', 'external')),  -- 空表示归属还没确认（如工种尚未登记）
    supplier_id         TEXT,
    ext_us              INTEGER CHECK(ext_us IS NULL OR (typeof(ext_us) = 'integer' AND ext_us BETWEEN 1 AND 3153600000000000)),
    ext_group_id        TEXT,
    setup_us            INTEGER CHECK(setup_us IS NULL OR (typeof(setup_us) = 'integer' AND setup_us BETWEEN 0 AND 900000000000000)),
    unit_us             INTEGER CHECK(unit_us IS NULL OR (typeof(unit_us) = 'integer' AND unit_us BETWEEN 0 AND 900000000000000)),
    status              TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'deleted')),
    source_confirmed_at TEXT CHECK (source_confirmed_at IS NULL OR (typeof(source_confirmed_at) = 'text' AND length(source_confirmed_at) > 0)),
    hours_confirmed_at  TEXT CHECK (hours_confirmed_at IS NULL OR (typeof(hours_confirmed_at) = 'text' AND length(hours_confirmed_at) > 0)),
    created_at          DATETIME DEFAULT CURRENT_TIMESTAMP,
    CHECK (hours_confirmed_at IS NULL OR source_confirmed_at IS NOT NULL),
    FOREIGN KEY (part_no) REFERENCES Parts(part_no) ON DELETE CASCADE,
    FOREIGN KEY (op_type_id) REFERENCES OpTypes(op_type_id),
    FOREIGN KEY (supplier_id) REFERENCES Suppliers(supplier_id),
    FOREIGN KEY (part_no, ext_group_id) REFERENCES ExternalGroups(part_no, group_id),
    UNIQUE (part_no, seq)
);
CREATE TABLE ExternalGroups (
    group_id        TEXT PRIMARY KEY NOT NULL CHECK(typeof(group_id) = 'text' AND length(group_id) > 0 AND instr(group_id, char(0)) = 0 AND trim(group_id, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288)) = group_id),
    part_no         TEXT NOT NULL,
    start_seq       INTEGER NOT NULL CHECK(typeof(start_seq) = 'integer' AND start_seq BETWEEN 1 AND 9007199254740991),
    end_seq         INTEGER NOT NULL CHECK(typeof(end_seq) = 'integer' AND end_seq BETWEEN 1 AND 9007199254740991),
    merge_mode      TEXT NOT NULL DEFAULT 'separate' CHECK(merge_mode IN ('separate', 'merged')),
    total_us        INTEGER CHECK(total_us IS NULL OR (typeof(total_us) = 'integer' AND total_us BETWEEN 1 AND 3153600000000000)),
    supplier_id     TEXT,
    remark          TEXT,
    created_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
    CHECK (start_seq <= end_seq),
    CHECK (merge_mode != 'merged' OR (supplier_id IS NOT NULL AND total_us IS NOT NULL)),
    FOREIGN KEY (part_no) REFERENCES Parts(part_no) ON DELETE CASCADE,
    FOREIGN KEY (supplier_id) REFERENCES Suppliers(supplier_id),
    UNIQUE (part_no, group_id)
);
CREATE INDEX idx_part_operations_source ON PartOperations(source);
CREATE INDEX idx_external_groups_part ON ExternalGroups(part_no);
CREATE INDEX idx_external_groups_supplier ON ExternalGroups(supplier_id);
CREATE INDEX idx_machines_status ON Machines(status);
CREATE TABLE Batches (
    batch_id        TEXT PRIMARY KEY NOT NULL CHECK(typeof(batch_id) = 'text' AND length(batch_id) > 0 AND instr(batch_id, char(0)) = 0 AND trim(batch_id, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288)) = batch_id),
    part_no         TEXT NOT NULL,
    part_name       TEXT,
    quantity        INTEGER NOT NULL CHECK(typeof(quantity) = 'integer' AND quantity BETWEEN 1 AND 9007199254740991),
    due_date        DATE,
    priority        TEXT NOT NULL DEFAULT 'normal' CHECK(priority IN ('normal', 'urgent', 'critical')),
    ready_status    TEXT NOT NULL DEFAULT 'yes' CHECK(ready_status IN ('yes', 'no', 'partial')),
    ready_date      DATE,                       -- 齐套日期（可选）：最早可开工日期（YYYY-MM-DD）
    remark          TEXT,
    created_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
    plan_code       TEXT CHECK(plan_code IS NULL OR (typeof(plan_code) = 'text' AND instr(plan_code, char(0)) = 0 AND length(trim(plan_code, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288))) > 0)),
    pinned          INTEGER NOT NULL DEFAULT 0 CHECK(pinned IN (0, 1)),
    FOREIGN KEY (part_no) REFERENCES Parts(part_no)
);
CREATE TABLE BatchOperations (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    op_code         TEXT NOT NULL UNIQUE CHECK(typeof(op_code) = 'text' AND length(op_code) > 0 AND instr(op_code, char(0)) = 0 AND trim(op_code, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288)) = op_code),
    batch_id        TEXT NOT NULL,
    piece_id        TEXT CHECK(piece_id IS NULL OR (typeof(piece_id) = 'text' AND length(piece_id) > 0 AND instr(piece_id, char(0)) = 0 AND trim(piece_id, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288)) = piece_id)),
    seq             INTEGER NOT NULL CHECK(typeof(seq) = 'integer' AND seq BETWEEN 1 AND 9007199254740991),
    op_type_id      TEXT,
    op_type_name    TEXT NOT NULL CHECK(typeof(op_type_name) = 'text' AND instr(op_type_name, char(0)) = 0 AND length(trim(op_type_name, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288))) > 0),
    source          TEXT NOT NULL DEFAULT 'internal' CHECK(source IN ('internal', 'external')),
    machine_id      TEXT,
    operator_id     TEXT,
    supplier_id     TEXT,
    setup_us        INTEGER CHECK(setup_us IS NULL OR (typeof(setup_us) = 'integer' AND setup_us BETWEEN 0 AND 900000000000000)),
    unit_us         INTEGER CHECK(unit_us IS NULL OR (typeof(unit_us) = 'integer' AND unit_us BETWEEN 0 AND 900000000000000)),
    ext_us          INTEGER CHECK(ext_us IS NULL OR (typeof(ext_us) = 'integer' AND ext_us BETWEEN 1 AND 3153600000000000)),
    created_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (batch_id) REFERENCES Batches(batch_id) ON DELETE CASCADE,
    FOREIGN KEY (machine_id) REFERENCES Machines(machine_id),
    FOREIGN KEY (operator_id) REFERENCES Operators(operator_id),
    FOREIGN KEY (supplier_id) REFERENCES Suppliers(supplier_id)
);
CREATE TABLE ScheduleHistory (
    version                      INTEGER PRIMARY KEY,
    plan_ref                     TEXT NOT NULL UNIQUE CHECK(length(plan_ref) = 48 AND plan_ref NOT GLOB '*[^0-9a-f]*'),
    schedule_time                DATETIME DEFAULT CURRENT_TIMESTAMP,
    adopted_at                   TEXT NOT NULL,
    batch_count                  INTEGER NOT NULL,
    op_count                     INTEGER NOT NULL CHECK(typeof(op_count) = 'integer' AND op_count BETWEEN 0 AND 9007199254740991),
    request_key                  TEXT,
    declared_operator            TEXT,
    application_operator         TEXT,
    reason                       TEXT,
    source_kind                  TEXT NOT NULL CHECK(source_kind IN ('candidate_adoption', 'trial_adoption')),
    source_ref                   TEXT NOT NULL,
    source_label                 TEXT,
    run_ref                      TEXT,
    draft_ref                    TEXT,
    accepted_at                  TEXT,
    finished_at                  TEXT,
    algorithm_json               TEXT,
    baseline_version             INTEGER,
    baseline_ref                 TEXT,
    baseline_kind                TEXT NOT NULL,
    baseline_captured_at         TEXT NOT NULL,
    baseline_captured_task_count INTEGER NOT NULL,
    material_policy_json         TEXT NOT NULL,
    operation_effort_json        TEXT,
    plan_start_time              TEXT NOT NULL,
    plan_end_time                TEXT NOT NULL,
    end_includes_point           INTEGER NOT NULL CHECK(end_includes_point IN (0, 1))
);
CREATE TABLE Schedule (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    version            INTEGER NOT NULL,
    task_ref           TEXT NOT NULL UNIQUE CHECK(length(task_ref) = 48 AND task_ref NOT GLOB '*[^0-9a-f]*'),
    op_id              INTEGER NOT NULL,
    op_code            TEXT NOT NULL CHECK(typeof(op_code) = 'text' AND length(op_code) > 0 AND instr(op_code, char(0)) = 0 AND trim(op_code, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288)) = op_code),
    operation_ref      TEXT NOT NULL,
    start_time         TEXT NOT NULL,
    end_time           TEXT NOT NULL,
    start_us           INTEGER NOT NULL CHECK(typeof(start_us) = 'integer' AND start_us BETWEEN -62135596800000000 AND 253402300799999999),
    end_us             INTEGER NOT NULL CHECK(typeof(end_us) = 'integer' AND end_us BETWEEN -62135596800000000 AND 253402300799999999),
    is_point_event     INTEGER NOT NULL,
    batch_id           TEXT NOT NULL,
    batch_priority     TEXT NOT NULL CHECK(batch_priority IN ('normal', 'urgent', 'critical')),
    piece_id           TEXT,
    seq                INTEGER NOT NULL CHECK(typeof(seq) = 'integer' AND seq BETWEEN 1 AND 9007199254740991),
    op_type_name       TEXT NOT NULL,
    op_type_ref        TEXT,
    op_type_label      TEXT,
    source             TEXT NOT NULL CHECK(source IN ('internal', 'external')),
    setup_us           INTEGER CHECK(setup_us IS NULL OR (typeof(setup_us) = 'integer' AND setup_us BETWEEN 0 AND 900000000000000)),
    unit_us            INTEGER CHECK(unit_us IS NULL OR (typeof(unit_us) = 'integer' AND unit_us BETWEEN 0 AND 900000000000000)),
    quantity           INTEGER,
    remaining_quantity INTEGER,
    batch_quantity     INTEGER,
    quantity_basis     TEXT NOT NULL CHECK(quantity_basis IN ('run_admission', 'trial_creation')),
    quantity_reason    TEXT,
    machine_id         TEXT,
    machine_ref        TEXT,
    machine_label      TEXT,
    operator_id        TEXT,
    operator_ref       TEXT,
    operator_label     TEXT,
    supplier_id        TEXT,
    supplier_ref       TEXT,
    supplier_label     TEXT,
    retention_reason   TEXT NOT NULL CHECK(retention_reason IN ('none', 'report_protected', 'group_derived', 'wip_continuation', 'hold_window', 'batch_pinned', 'baseline_fill')),
    basis_kind         TEXT NOT NULL CHECK(basis_kind IN ('planned', 'execution_seed', 'group_actual_derived')),
    entry_report_ref   TEXT CHECK(entry_report_ref IS NULL OR (length(entry_report_ref) = 48 AND entry_report_ref NOT GLOB '*[^0-9a-f]*')),
    exit_report_ref    TEXT CHECK(exit_report_ref IS NULL OR (length(exit_report_ref) = 48 AND exit_report_ref NOT GLOB '*[^0-9a-f]*')),
    pause_ref          TEXT CHECK(pause_ref IS NULL OR (length(pause_ref) = 48 AND pause_ref NOT GLOB '*[^0-9a-f]*')),
    first_actual_start_us INTEGER CHECK(first_actual_start_us IS NULL OR (typeof(first_actual_start_us) = 'integer' AND first_actual_start_us BETWEEN -62135596800000000 AND 253402300799999999)),
    created_at         DATETIME DEFAULT CURRENT_TIMESTAMP,
    CHECK (start_us <= end_us),
    CHECK ((basis_kind = 'execution_seed') = (retention_reason = 'report_protected')),
    CHECK ((basis_kind = 'execution_seed') = (entry_report_ref IS NOT NULL)),
    CHECK ((basis_kind = 'execution_seed') = (exit_report_ref IS NOT NULL)),
    CHECK (basis_kind != 'execution_seed' OR first_actual_start_us IS NULL),
    CHECK (pause_ref IS NULL OR (source = 'internal' AND basis_kind = 'planned' AND retention_reason != 'wip_continuation')),
    CHECK (is_point_event = (start_us = end_us)),
    CHECK ((source = 'internal' AND setup_us IS NOT NULL AND unit_us IS NOT NULL) OR source = 'external'),
    FOREIGN KEY (version, batch_id) REFERENCES ScheduleVersionBatches(version, batch_id),
    FOREIGN KEY (operation_ref) REFERENCES WorkbenchPlanSourceRefs(ref),
    FOREIGN KEY (machine_id) REFERENCES Machines(machine_id),
    FOREIGN KEY (operator_id) REFERENCES Operators(operator_id)
);
CREATE TABLE ScheduleVersionSeq (
    version         INTEGER PRIMARY KEY AUTOINCREMENT
);
CREATE TABLE WorkCalendar (
    date            DATE NOT NULL PRIMARY KEY,
    day_type        TEXT NOT NULL CHECK(day_type IN ('workday', 'holiday')),
    efficiency_bp   INTEGER NOT NULL CHECK(typeof(efficiency_bp) = 'integer' AND efficiency_bp BETWEEN 1 AND 20000),
    allow_normal    TEXT NOT NULL CHECK(allow_normal IN ('yes', 'no')),
    allow_urgent    TEXT NOT NULL CHECK(allow_urgent IN ('yes', 'no')),
    remark          TEXT,
    periods_json    TEXT NOT NULL               -- 工作时段数组；[] 表示零工时，起止与工时都由它现算
);
CREATE TABLE OperatorCalendar (
    operator_id     TEXT NOT NULL,
    date            DATE NOT NULL,
    day_type        TEXT NOT NULL CHECK(day_type IN ('workday', 'holiday')),
    efficiency_bp   INTEGER NOT NULL CHECK(typeof(efficiency_bp) = 'integer' AND efficiency_bp BETWEEN 1 AND 20000),
    allow_normal    TEXT NOT NULL CHECK(allow_normal IN ('yes', 'no')),
    allow_urgent    TEXT NOT NULL CHECK(allow_urgent IN ('yes', 'no')),
    remark          TEXT,
    periods_json    TEXT NOT NULL,              -- 工作时段数组；[] 表示零工时，起止与工时都由它现算
    PRIMARY KEY (operator_id, date),
    FOREIGN KEY (operator_id) REFERENCES Operators(operator_id)
);
CREATE INDEX idx_operator_calendar_date ON OperatorCalendar(date);
CREATE TABLE ScheduleConfig (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    config_key      TEXT NOT NULL UNIQUE,
    config_value    TEXT NOT NULL,
    description     TEXT,
    updated_at      DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE SystemConfig (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    config_key      TEXT NOT NULL UNIQUE,
    config_value    TEXT NOT NULL,
    description     TEXT,
    updated_at      DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE SystemJobState (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    job_key         TEXT NOT NULL UNIQUE,
    last_run_time   DATETIME,
    last_run_detail TEXT,
    updated_at      DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX idx_batches_part_no ON Batches(part_no);
CREATE INDEX idx_batches_priority ON Batches(priority);
CREATE INDEX idx_batches_due_date ON Batches(due_date);
CREATE INDEX idx_batch_operations_batch ON BatchOperations(batch_id);
CREATE UNIQUE INDEX idx_batch_ops_whole_unique ON BatchOperations(batch_id, seq) WHERE piece_id IS NULL;
CREATE UNIQUE INDEX idx_batch_ops_piece_unique ON BatchOperations(batch_id, seq, piece_id) WHERE piece_id IS NOT NULL;
CREATE INDEX idx_batches_plan_code ON Batches(plan_code) WHERE plan_code IS NOT NULL;
CREATE INDEX idx_schedule_op ON Schedule(op_id);
CREATE INDEX idx_schedule_machine ON Schedule(machine_id);
CREATE INDEX idx_schedule_operator ON Schedule(operator_id);
CREATE TABLE OperationLogs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    log_time        DATETIME DEFAULT CURRENT_TIMESTAMP,
    log_level       TEXT NOT NULL,
    module          TEXT NOT NULL,
    action          TEXT NOT NULL,
    target_type     TEXT,
    target_id       TEXT,
    operator        TEXT,
    detail          TEXT,
    error_code      TEXT,
    error_message   TEXT
);
CREATE INDEX idx_operation_logs_time ON OperationLogs(log_time);
CREATE INDEX idx_operation_logs_module ON OperationLogs(module);
CREATE TABLE Materials (
    material_id     TEXT PRIMARY KEY NOT NULL CHECK(typeof(material_id) = 'text' AND length(material_id) > 0 AND instr(material_id, char(0)) = 0 AND trim(material_id, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288)) = material_id),
    name            TEXT NOT NULL,
    spec            TEXT,
    unit            TEXT,
    stock_qty       REAL DEFAULT 0,
    status          TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'inactive')),
    remark          TEXT,
    created_at      DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE BatchMaterials (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id                 TEXT NOT NULL,
    material_id              TEXT NOT NULL,
    required_qty             REAL NOT NULL CHECK(typeof(required_qty) IN ('integer', 'real') AND required_qty > 0 AND required_qty <= 9007199254740991),
    available_qty            REAL NOT NULL DEFAULT 0 CHECK(typeof(available_qty) IN ('integer', 'real') AND available_qty >= 0 AND available_qty <= 9007199254740991),
    ready_status             TEXT NOT NULL DEFAULT 'no' CHECK(ready_status IN ('yes', 'no', 'partial')),
    reviewed_batch_quantity  INTEGER,
    quantity_review_required INTEGER NOT NULL DEFAULT 0,
    CHECK(typeof(quantity_review_required) = 'integer' AND quantity_review_required IN (0, 1) AND (reviewed_batch_quantity IS NULL OR (typeof(reviewed_batch_quantity) = 'integer' AND reviewed_batch_quantity BETWEEN 1 AND 9007199254740991 AND quantity_review_required = 0))),
    FOREIGN KEY (batch_id) REFERENCES Batches(batch_id) ON DELETE CASCADE,
    FOREIGN KEY (material_id) REFERENCES Materials(material_id)
);
CREATE UNIQUE INDEX idx_schedule_version_op_ref_unique ON Schedule(version, operation_ref);
CREATE INDEX idx_schedule_version_page ON Schedule(version, start_us ASC, id ASC);
CREATE INDEX idx_schedule_version_span ON Schedule(version, end_us, start_us);
CREATE INDEX idx_schedule_version_batch ON Schedule(version, batch_id);
CREATE INDEX idx_schedule_operation_ref_version ON Schedule(operation_ref, version);
CREATE TABLE WorkbenchEntityRefs (
        ref TEXT PRIMARY KEY NOT NULL CHECK(length(ref) = 48 AND ref NOT GLOB '*[^0-9a-f]*'),
        kind TEXT NOT NULL,
        entity_key TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1 CHECK(typeof(revision) = 'integer' AND revision > 0),
        active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0, 1)),
        created_at_utc TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    );
CREATE TABLE WorkbenchCommandReceipts (
        request_key TEXT PRIMARY KEY NOT NULL CHECK(length(request_key) BETWEEN 16 AND 128),
        receipt_ref TEXT NOT NULL UNIQUE CHECK(length(receipt_ref) = 32 AND receipt_ref NOT GLOB '*[^0-9a-f]*'),
        action TEXT NOT NULL,
        context_ref TEXT NOT NULL,
        outcome_json TEXT NOT NULL,
        input_json TEXT NOT NULL,
        committed_at_utc TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    );
CREATE UNIQUE INDEX idx_workbench_refs_active_key ON WorkbenchEntityRefs(kind, entity_key) WHERE active = 1;
CREATE INDEX idx_workbench_refs_kind ON WorkbenchEntityRefs(kind, active);
CREATE INDEX idx_workbench_batch_materials_material ON BatchMaterials(material_id);
CREATE TRIGGER wb_ref_part_insert AFTER INSERT ON "Parts" BEGIN
            INSERT INTO WorkbenchEntityRefs(ref, kind, entity_key)
                VALUES(lower(hex(randomblob(24))), 'part', CAST(NEW."part_no" AS TEXT));
        END;
CREATE TRIGGER wb_ref_part_update AFTER UPDATE OF "part_no", "part_name", "route_raw", "route_parsed", "remark", "created_at", "updated_at" ON "Parts" BEGIN
            UPDATE WorkbenchEntityRefs SET entity_key = CAST(NEW."part_no" AS TEXT), revision = revision + 1
                WHERE kind = 'part' AND entity_key = CAST(OLD."part_no" AS TEXT) AND active = 1;
        END;
CREATE TRIGGER wb_ref_part_delete AFTER DELETE ON "Parts" BEGIN
            UPDATE WorkbenchEntityRefs SET active = 0, revision = revision + 1
                WHERE kind = 'part' AND entity_key = CAST(OLD."part_no" AS TEXT) AND active = 1;
        END;
CREATE TRIGGER wb_ref_op_type_insert AFTER INSERT ON "OpTypes" BEGIN
            INSERT INTO WorkbenchEntityRefs(ref, kind, entity_key)
                VALUES(lower(hex(randomblob(24))), 'op_type', CAST(NEW."op_type_id" AS TEXT));
        END;
CREATE TRIGGER wb_ref_op_type_update AFTER UPDATE ON "OpTypes" BEGIN
            UPDATE WorkbenchEntityRefs SET entity_key = CAST(NEW."op_type_id" AS TEXT), revision = revision + 1
                WHERE kind = 'op_type' AND entity_key = CAST(OLD."op_type_id" AS TEXT) AND active = 1;
        END;
CREATE TRIGGER wb_ref_op_type_delete AFTER DELETE ON "OpTypes" BEGIN
            UPDATE WorkbenchEntityRefs SET active = 0, revision = revision + 1
                WHERE kind = 'op_type' AND entity_key = CAST(OLD."op_type_id" AS TEXT) AND active = 1;
        END;
CREATE TRIGGER wb_ref_machine_insert AFTER INSERT ON "Machines" BEGIN
            INSERT INTO WorkbenchEntityRefs(ref, kind, entity_key)
                VALUES(lower(hex(randomblob(24))), 'machine', CAST(NEW."machine_id" AS TEXT));
        END;
CREATE TRIGGER wb_ref_machine_update AFTER UPDATE ON "Machines" BEGIN
            UPDATE WorkbenchEntityRefs SET entity_key = CAST(NEW."machine_id" AS TEXT), revision = revision + 1
                WHERE kind = 'machine' AND entity_key = CAST(OLD."machine_id" AS TEXT) AND active = 1;
        END;
CREATE TRIGGER wb_ref_machine_delete AFTER DELETE ON "Machines" BEGIN
            UPDATE WorkbenchEntityRefs SET active = 0, revision = revision + 1
                WHERE kind = 'machine' AND entity_key = CAST(OLD."machine_id" AS TEXT) AND active = 1;
        END;
CREATE TRIGGER wb_ref_operator_insert AFTER INSERT ON "Operators" BEGIN
            INSERT INTO WorkbenchEntityRefs(ref, kind, entity_key)
                VALUES(lower(hex(randomblob(24))), 'operator', CAST(NEW."operator_id" AS TEXT));
        END;
CREATE TRIGGER wb_ref_operator_update AFTER UPDATE ON "Operators" BEGIN
            UPDATE WorkbenchEntityRefs SET entity_key = CAST(NEW."operator_id" AS TEXT), revision = revision + 1
                WHERE kind = 'operator' AND entity_key = CAST(OLD."operator_id" AS TEXT) AND active = 1;
        END;
CREATE TRIGGER wb_ref_operator_delete AFTER DELETE ON "Operators" BEGIN
            UPDATE WorkbenchEntityRefs SET active = 0, revision = revision + 1
                WHERE kind = 'operator' AND entity_key = CAST(OLD."operator_id" AS TEXT) AND active = 1;
        END;
CREATE TRIGGER wb_ref_supplier_insert AFTER INSERT ON "Suppliers" BEGIN
            INSERT INTO WorkbenchEntityRefs(ref, kind, entity_key)
                VALUES(lower(hex(randomblob(24))), 'supplier', CAST(NEW."supplier_id" AS TEXT));
        END;
CREATE TRIGGER wb_ref_supplier_update AFTER UPDATE ON "Suppliers" BEGIN
            UPDATE WorkbenchEntityRefs SET entity_key = CAST(NEW."supplier_id" AS TEXT), revision = revision + 1
                WHERE kind = 'supplier' AND entity_key = CAST(OLD."supplier_id" AS TEXT) AND active = 1;
        END;
CREATE TRIGGER wb_ref_supplier_delete AFTER DELETE ON "Suppliers" BEGIN
            UPDATE WorkbenchEntityRefs SET active = 0, revision = revision + 1
                WHERE kind = 'supplier' AND entity_key = CAST(OLD."supplier_id" AS TEXT) AND active = 1;
        END;
CREATE TRIGGER wb_ref_material_insert AFTER INSERT ON "Materials" BEGIN
            INSERT INTO WorkbenchEntityRefs(ref, kind, entity_key)
                VALUES(lower(hex(randomblob(24))), 'material', CAST(NEW."material_id" AS TEXT));
        END;
CREATE TRIGGER wb_ref_material_update AFTER UPDATE ON "Materials" BEGIN
            UPDATE WorkbenchEntityRefs SET entity_key = CAST(NEW."material_id" AS TEXT), revision = revision + 1
                WHERE kind = 'material' AND entity_key = CAST(OLD."material_id" AS TEXT) AND active = 1;
        END;
CREATE TRIGGER wb_ref_material_delete AFTER DELETE ON "Materials" BEGIN
            UPDATE WorkbenchEntityRefs SET active = 0, revision = revision + 1
                WHERE kind = 'material' AND entity_key = CAST(OLD."material_id" AS TEXT) AND active = 1;
        END;
CREATE TRIGGER wb_ref_calendar_insert AFTER INSERT ON "WorkCalendar" BEGIN
            INSERT INTO WorkbenchEntityRefs(ref, kind, entity_key)
                VALUES(lower(hex(randomblob(24))), 'calendar', CAST(NEW."date" AS TEXT));
        END;
CREATE TRIGGER wb_ref_calendar_update AFTER UPDATE ON "WorkCalendar" BEGIN
            UPDATE WorkbenchEntityRefs SET entity_key = CAST(NEW."date" AS TEXT), revision = revision + 1
                WHERE kind = 'calendar' AND entity_key = CAST(OLD."date" AS TEXT) AND active = 1;
        END;
CREATE TRIGGER wb_ref_calendar_delete AFTER DELETE ON "WorkCalendar" BEGIN
            UPDATE WorkbenchEntityRefs SET active = 0, revision = revision + 1
                WHERE kind = 'calendar' AND entity_key = CAST(OLD."date" AS TEXT) AND active = 1;
        END;
CREATE TRIGGER wb_ref_operator_calendar_insert AFTER INSERT ON "OperatorCalendar" BEGIN
            INSERT INTO WorkbenchEntityRefs(ref, kind, entity_key)
                VALUES(lower(hex(randomblob(24))), 'operator_calendar', replace(replace(CAST(NEW."operator_id" AS TEXT), '%', '%25'), ':', '%3A') || ':' || replace(replace(CAST(NEW."date" AS TEXT), '%', '%25'), ':', '%3A'));
        END;
CREATE TRIGGER wb_ref_operator_calendar_update AFTER UPDATE ON "OperatorCalendar" BEGIN
            UPDATE WorkbenchEntityRefs SET entity_key = replace(replace(CAST(NEW."operator_id" AS TEXT), '%', '%25'), ':', '%3A') || ':' || replace(replace(CAST(NEW."date" AS TEXT), '%', '%25'), ':', '%3A'), revision = revision + 1
                WHERE kind = 'operator_calendar' AND entity_key = replace(replace(CAST(OLD."operator_id" AS TEXT), '%', '%25'), ':', '%3A') || ':' || replace(replace(CAST(OLD."date" AS TEXT), '%', '%25'), ':', '%3A') AND active = 1;
        END;
CREATE TRIGGER wb_ref_operator_calendar_delete AFTER DELETE ON "OperatorCalendar" BEGIN
            UPDATE WorkbenchEntityRefs SET active = 0, revision = revision + 1
                WHERE kind = 'operator_calendar' AND entity_key = replace(replace(CAST(OLD."operator_id" AS TEXT), '%', '%25'), ':', '%3A') || ':' || replace(replace(CAST(OLD."date" AS TEXT), '%', '%25'), ':', '%3A') AND active = 1;
        END;
CREATE TRIGGER wb_ref_batch_insert AFTER INSERT ON "Batches" BEGIN
            INSERT INTO WorkbenchEntityRefs(ref, kind, entity_key)
                VALUES(lower(hex(randomblob(24))), 'batch', CAST(NEW."batch_id" AS TEXT));
        END;
CREATE TRIGGER wb_ref_batch_update AFTER UPDATE ON "Batches" BEGIN
            UPDATE WorkbenchEntityRefs SET entity_key = CAST(NEW."batch_id" AS TEXT), revision = revision + 1
                WHERE kind = 'batch' AND entity_key = CAST(OLD."batch_id" AS TEXT) AND active = 1;
        END;
CREATE TRIGGER wb_ref_batch_delete AFTER DELETE ON "Batches" BEGIN
            UPDATE WorkbenchEntityRefs SET active = 0, revision = revision + 1
                WHERE kind = 'batch' AND entity_key = CAST(OLD."batch_id" AS TEXT) AND active = 1;
        END;
CREATE TABLE WorkbenchMachineGroups (
        group_id TEXT PRIMARY KEY NOT NULL CHECK(typeof(group_id) = 'text' AND length(group_id) > 0 AND instr(group_id, char(0)) = 0 AND trim(group_id, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288)) = group_id), name TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'inactive')),
        remark TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
CREATE TABLE WorkbenchMachineGroupMembers (
        machine_id TEXT PRIMARY KEY NOT NULL REFERENCES Machines(machine_id) ON DELETE CASCADE,
        group_id TEXT NOT NULL REFERENCES WorkbenchMachineGroups(group_id)
    );
CREATE TABLE WorkbenchShiftProfiles (
        profile_id TEXT PRIMARY KEY NOT NULL CHECK(typeof(profile_id) = 'text' AND length(profile_id) > 0 AND instr(profile_id, char(0)) = 0 AND trim(profile_id, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288)) = profile_id), name TEXT NOT NULL UNIQUE,
        anchor_date TEXT NOT NULL, cycle_days INTEGER NOT NULL CHECK(typeof(cycle_days) = 'integer' AND cycle_days BETWEEN 1 AND 366),
        status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'inactive')),
        remark TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
CREATE TABLE WorkbenchShiftPatternDays (
        profile_id TEXT NOT NULL REFERENCES WorkbenchShiftProfiles(profile_id) ON DELETE CASCADE,
        day_offset INTEGER NOT NULL CHECK(typeof(day_offset) = 'integer' AND day_offset BETWEEN 0 AND 365),
        is_rest INTEGER NOT NULL CHECK(is_rest IN (0, 1)),
        periods_json TEXT NOT NULL,
        PRIMARY KEY(profile_id, day_offset)
    );
CREATE TABLE WorkbenchOperatorProfiles (
        operator_id TEXT PRIMARY KEY NOT NULL REFERENCES Operators(operator_id) ON DELETE CASCADE,
        shift_profile_id TEXT REFERENCES WorkbenchShiftProfiles(profile_id),
        skills_declared INTEGER NOT NULL DEFAULT 0 CHECK(skills_declared IN (0, 1)),
        inactive_reason TEXT CHECK(inactive_reason IS NULL OR inactive_reason IN ('leave', 'disabled'))
    );
CREATE TABLE WorkbenchSupplierOpTypes (
        supplier_id TEXT NOT NULL REFERENCES Suppliers(supplier_id) ON DELETE CASCADE,
        op_type_id TEXT NOT NULL REFERENCES OpTypes(op_type_id),
        PRIMARY KEY(supplier_id, op_type_id)
    );
CREATE TABLE WorkbenchSupplierProfiles (
        supplier_id TEXT PRIMARY KEY NOT NULL REFERENCES Suppliers(supplier_id) ON DELETE CASCADE,
        inactive_reason TEXT CHECK(inactive_reason IS NULL OR inactive_reason IN ('pending_review', 'disabled'))
    );
CREATE TABLE WorkbenchOpTypePolicies (
        op_type_id TEXT PRIMARY KEY NOT NULL REFERENCES OpTypes(op_type_id) ON DELETE CASCADE,
        default_merge_mode TEXT NOT NULL CHECK(default_merge_mode IN ('separate', 'merged'))
    );
CREATE INDEX idx_wb_machine_members_group ON WorkbenchMachineGroupMembers(group_id);
CREATE INDEX idx_wb_operator_profiles_shift ON WorkbenchOperatorProfiles(shift_profile_id);
CREATE INDEX idx_wb_supplier_op_types_op ON WorkbenchSupplierOpTypes(op_type_id);
CREATE INDEX idx_wb_operator_skill_op ON OperatorSkill(op_type_id);
CREATE TRIGGER wb_ref_machine_group_insert AFTER INSERT ON "WorkbenchMachineGroups" BEGIN
            INSERT INTO WorkbenchEntityRefs(ref, kind, entity_key)
                VALUES(lower(hex(randomblob(24))), 'machine_group', CAST(NEW."group_id" AS TEXT));
        END;
CREATE TRIGGER wb_ref_machine_group_update AFTER UPDATE ON "WorkbenchMachineGroups" BEGIN
            UPDATE WorkbenchEntityRefs SET entity_key = CAST(NEW."group_id" AS TEXT), revision = revision + 1
                WHERE kind = 'machine_group' AND entity_key = CAST(OLD."group_id" AS TEXT) AND active = 1;
        END;
CREATE TRIGGER wb_ref_machine_group_delete AFTER DELETE ON "WorkbenchMachineGroups" BEGIN
            UPDATE WorkbenchEntityRefs SET active = 0, revision = revision + 1
                WHERE kind = 'machine_group' AND entity_key = CAST(OLD."group_id" AS TEXT) AND active = 1;
        END;
CREATE TRIGGER wb_ref_shift_profile_insert AFTER INSERT ON "WorkbenchShiftProfiles" BEGIN
            INSERT INTO WorkbenchEntityRefs(ref, kind, entity_key)
                VALUES(lower(hex(randomblob(24))), 'shift_profile', CAST(NEW."profile_id" AS TEXT));
        END;
CREATE TRIGGER wb_ref_shift_profile_update AFTER UPDATE ON "WorkbenchShiftProfiles" BEGIN
            UPDATE WorkbenchEntityRefs SET entity_key = CAST(NEW."profile_id" AS TEXT), revision = revision + 1
                WHERE kind = 'shift_profile' AND entity_key = CAST(OLD."profile_id" AS TEXT) AND active = 1;
        END;
CREATE TRIGGER wb_ref_shift_profile_delete AFTER DELETE ON "WorkbenchShiftProfiles" BEGIN
            UPDATE WorkbenchEntityRefs SET active = 0, revision = revision + 1
                WHERE kind = 'shift_profile' AND entity_key = CAST(OLD."profile_id" AS TEXT) AND active = 1;
        END;
CREATE TRIGGER wb_resource_touch_workbenchmachinegroupmembers_insert AFTER INSERT ON "WorkbenchMachineGroupMembers" BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE active = 1 AND ((kind = 'machine' AND entity_key IN (NEW."machine_id")) OR (kind = 'machine_group' AND entity_key IN (NEW."group_id")));
        END;
CREATE TRIGGER wb_resource_touch_workbenchmachinegroupmembers_update AFTER UPDATE ON "WorkbenchMachineGroupMembers" BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE active = 1 AND ((kind = 'machine' AND entity_key IN (OLD."machine_id", NEW."machine_id")) OR (kind = 'machine_group' AND entity_key IN (OLD."group_id", NEW."group_id")));
        END;
CREATE TRIGGER wb_resource_touch_workbenchmachinegroupmembers_delete AFTER DELETE ON "WorkbenchMachineGroupMembers" BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE active = 1 AND ((kind = 'machine' AND entity_key IN (OLD."machine_id")) OR (kind = 'machine_group' AND entity_key IN (OLD."group_id")));
        END;
CREATE TRIGGER wb_resource_touch_workbenchshiftpatterndays_insert AFTER INSERT ON "WorkbenchShiftPatternDays" BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE active = 1 AND ((kind = 'shift_profile' AND entity_key IN (NEW."profile_id")));
        END;
CREATE TRIGGER wb_resource_touch_workbenchshiftpatterndays_update AFTER UPDATE ON "WorkbenchShiftPatternDays" BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE active = 1 AND ((kind = 'shift_profile' AND entity_key IN (OLD."profile_id", NEW."profile_id")));
        END;
CREATE TRIGGER wb_resource_touch_workbenchshiftpatterndays_delete AFTER DELETE ON "WorkbenchShiftPatternDays" BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE active = 1 AND ((kind = 'shift_profile' AND entity_key IN (OLD."profile_id")));
        END;
CREATE TRIGGER wb_resource_touch_workbenchoperatorprofiles_insert AFTER INSERT ON "WorkbenchOperatorProfiles" BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE active = 1 AND ((kind = 'operator' AND entity_key IN (NEW."operator_id")));
        END;
CREATE TRIGGER wb_resource_touch_workbenchoperatorprofiles_update AFTER UPDATE ON "WorkbenchOperatorProfiles" BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE active = 1 AND ((kind = 'operator' AND entity_key IN (OLD."operator_id", NEW."operator_id")));
        END;
CREATE TRIGGER wb_resource_touch_workbenchoperatorprofiles_delete AFTER DELETE ON "WorkbenchOperatorProfiles" BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE active = 1 AND ((kind = 'operator' AND entity_key IN (OLD."operator_id")));
        END;
CREATE TRIGGER wb_resource_touch_workbenchsupplieroptypes_insert AFTER INSERT ON "WorkbenchSupplierOpTypes" BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE active = 1 AND ((kind = 'supplier' AND entity_key IN (NEW."supplier_id")) OR (kind = 'op_type' AND entity_key IN (NEW."op_type_id")));
        END;
CREATE TRIGGER wb_resource_touch_workbenchsupplieroptypes_update AFTER UPDATE ON "WorkbenchSupplierOpTypes" BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE active = 1 AND ((kind = 'supplier' AND entity_key IN (OLD."supplier_id", NEW."supplier_id")) OR (kind = 'op_type' AND entity_key IN (OLD."op_type_id", NEW."op_type_id")));
        END;
CREATE TRIGGER wb_resource_touch_workbenchsupplieroptypes_delete AFTER DELETE ON "WorkbenchSupplierOpTypes" BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE active = 1 AND ((kind = 'supplier' AND entity_key IN (OLD."supplier_id")) OR (kind = 'op_type' AND entity_key IN (OLD."op_type_id")));
        END;
CREATE TRIGGER wb_resource_touch_workbenchsupplierprofiles_insert AFTER INSERT ON "WorkbenchSupplierProfiles" BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE active = 1 AND ((kind = 'supplier' AND entity_key IN (NEW."supplier_id")));
        END;
CREATE TRIGGER wb_resource_touch_workbenchsupplierprofiles_update AFTER UPDATE ON "WorkbenchSupplierProfiles" BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE active = 1 AND ((kind = 'supplier' AND entity_key IN (OLD."supplier_id", NEW."supplier_id")));
        END;
CREATE TRIGGER wb_resource_touch_workbenchsupplierprofiles_delete AFTER DELETE ON "WorkbenchSupplierProfiles" BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE active = 1 AND ((kind = 'supplier' AND entity_key IN (OLD."supplier_id")));
        END;
CREATE TRIGGER wb_resource_touch_workbenchoptypepolicies_insert AFTER INSERT ON "WorkbenchOpTypePolicies" BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE active = 1 AND ((kind = 'op_type' AND entity_key IN (NEW."op_type_id")));
        END;
CREATE TRIGGER wb_resource_touch_workbenchoptypepolicies_update AFTER UPDATE ON "WorkbenchOpTypePolicies" BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE active = 1 AND ((kind = 'op_type' AND entity_key IN (OLD."op_type_id", NEW."op_type_id")));
        END;
CREATE TRIGGER wb_resource_touch_workbenchoptypepolicies_delete AFTER DELETE ON "WorkbenchOpTypePolicies" BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE active = 1 AND ((kind = 'op_type' AND entity_key IN (OLD."op_type_id")));
        END;
CREATE TRIGGER wb_resource_touch_operatorskill_insert AFTER INSERT ON "OperatorSkill" BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE active = 1 AND ((kind = 'operator' AND entity_key IN (NEW."operator_id")) OR (kind = 'op_type' AND entity_key IN (NEW."op_type_id")));
        END;
CREATE TRIGGER wb_resource_touch_operatorskill_update AFTER UPDATE ON "OperatorSkill" BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE active = 1 AND ((kind = 'operator' AND entity_key IN (OLD."operator_id", NEW."operator_id")) OR (kind = 'op_type' AND entity_key IN (OLD."op_type_id", NEW."op_type_id")));
        END;
CREATE TRIGGER wb_resource_touch_operatorskill_delete AFTER DELETE ON "OperatorSkill" BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE active = 1 AND ((kind = 'operator' AND entity_key IN (OLD."operator_id")) OR (kind = 'op_type' AND entity_key IN (OLD."op_type_id")));
        END;
CREATE TRIGGER wb_resource_touch_operatormachine_insert AFTER INSERT ON "OperatorMachine" BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE active = 1 AND ((kind = 'operator' AND entity_key IN (NEW."operator_id")) OR (kind = 'machine' AND entity_key IN (NEW."machine_id")));
        END;
CREATE TRIGGER wb_resource_touch_operatormachine_update AFTER UPDATE ON "OperatorMachine" BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE active = 1 AND ((kind = 'operator' AND entity_key IN (OLD."operator_id", NEW."operator_id")) OR (kind = 'machine' AND entity_key IN (OLD."machine_id", NEW."machine_id")));
        END;
CREATE TRIGGER wb_resource_touch_operatormachine_delete AFTER DELETE ON "OperatorMachine" BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE active = 1 AND ((kind = 'operator' AND entity_key IN (OLD."operator_id")) OR (kind = 'machine' AND entity_key IN (OLD."machine_id")));
        END;
CREATE TRIGGER wb_resource_shift_members_insert AFTER INSERT ON WorkbenchOperatorProfiles BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE active = 1 AND kind = 'shift_profile' AND entity_key IN (NEW.shift_profile_id);
        END;
CREATE TRIGGER wb_resource_shift_members_update AFTER UPDATE ON WorkbenchOperatorProfiles WHEN OLD.shift_profile_id IS NOT NEW.shift_profile_id OR OLD.operator_id IS NOT NEW.operator_id BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE active = 1 AND kind = 'shift_profile' AND entity_key IN (OLD.shift_profile_id, NEW.shift_profile_id);
        END;
CREATE TRIGGER wb_resource_shift_members_delete AFTER DELETE ON WorkbenchOperatorProfiles BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE active = 1 AND kind = 'shift_profile' AND entity_key IN (OLD.shift_profile_id);
        END;
CREATE TRIGGER wb_resource_operator_status_reason AFTER UPDATE OF status ON Operators BEGIN
            UPDATE WorkbenchOperatorProfiles SET inactive_reason = NULL WHERE operator_id = NEW.operator_id AND inactive_reason IS NOT NULL;
        END;
CREATE TRIGGER wb_resource_supplier_status_reason AFTER UPDATE OF status ON Suppliers BEGIN
            UPDATE WorkbenchSupplierProfiles SET inactive_reason = NULL WHERE supplier_id = NEW.supplier_id AND inactive_reason IS NOT NULL;
        END;
CREATE INDEX idx_part_operations_ext_group ON PartOperations(ext_group_id);
CREATE INDEX idx_part_operations_part_status ON PartOperations(part_no, status);
CREATE TRIGGER wb_ref_template_operation_insert AFTER INSERT ON "PartOperations" BEGIN
            INSERT INTO WorkbenchEntityRefs(ref, kind, entity_key)
                VALUES(lower(hex(randomblob(24))), 'template_operation', CAST(NEW."id" AS TEXT));
        END;
CREATE TRIGGER wb_ref_template_operation_update AFTER UPDATE OF "id", "part_no", "seq", "op_type_id", "op_type_name", "source", "supplier_id", "ext_us", "ext_group_id", "setup_us", "unit_us", "status", "created_at" ON "PartOperations" BEGIN
            UPDATE WorkbenchEntityRefs SET entity_key = CAST(NEW."id" AS TEXT), revision = revision + 1
                WHERE kind = 'template_operation' AND entity_key = CAST(OLD."id" AS TEXT) AND active = 1;
        END;
CREATE TRIGGER wb_ref_template_operation_delete AFTER DELETE ON "PartOperations" BEGIN
            UPDATE WorkbenchEntityRefs SET active = 0, revision = revision + 1
                WHERE kind = 'template_operation' AND entity_key = CAST(OLD."id" AS TEXT) AND active = 1;
        END;
CREATE TRIGGER wb_ref_template_external_group_insert AFTER INSERT ON "ExternalGroups" BEGIN
            INSERT INTO WorkbenchEntityRefs(ref, kind, entity_key)
                VALUES(lower(hex(randomblob(24))), 'template_external_group', CAST(NEW."group_id" AS TEXT));
        END;
CREATE TRIGGER wb_ref_template_external_group_update AFTER UPDATE ON "ExternalGroups" BEGIN
            UPDATE WorkbenchEntityRefs SET entity_key = CAST(NEW."group_id" AS TEXT), revision = revision + 1
                WHERE kind = 'template_external_group' AND entity_key = CAST(OLD."group_id" AS TEXT) AND active = 1;
        END;
CREATE TRIGGER wb_ref_template_external_group_delete AFTER DELETE ON "ExternalGroups" BEGIN
            UPDATE WorkbenchEntityRefs SET active = 0, revision = revision + 1
                WHERE kind = 'template_external_group' AND entity_key = CAST(OLD."group_id" AS TEXT) AND active = 1;
        END;
CREATE TABLE WorkbenchPlanSourceRefs (
        ref TEXT PRIMARY KEY NOT NULL CHECK(length(ref) = 48 AND ref NOT GLOB '*[^0-9a-f]*'),
        source_key TEXT NOT NULL,
        active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0, 1))
    );
CREATE UNIQUE INDEX idx_wb_plan_source_key ON WorkbenchPlanSourceRefs(source_key) WHERE active = 1;
CREATE TRIGGER wb_plan_operation_insert AFTER INSERT ON "BatchOperations" BEGIN INSERT INTO WorkbenchPlanSourceRefs(ref, source_key) VALUES (lower(hex(randomblob(24))), CAST(NEW."id" AS TEXT)); END;
CREATE TRIGGER wb_plan_operation_delete AFTER DELETE ON "BatchOperations" BEGIN UPDATE WorkbenchPlanSourceRefs SET active = 0 WHERE active = 1 AND source_key = CAST(OLD."id" AS TEXT); END;
CREATE TABLE ScheduleVersionBatches (
    version     INTEGER NOT NULL,
    batch_ref   TEXT NOT NULL,
    batch_id    TEXT NOT NULL CHECK(typeof(batch_id) = 'text' AND length(batch_id) > 0 AND instr(batch_id, char(0)) = 0 AND trim(batch_id, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288)) = batch_id),
    plan_code   TEXT CHECK(plan_code IS NULL OR (typeof(plan_code) = 'text' AND instr(plan_code, char(0)) = 0 AND length(trim(plan_code, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288))) > 0)),
    part_no     TEXT NOT NULL CHECK(typeof(part_no) = 'text' AND length(part_no) > 0 AND instr(part_no, char(0)) = 0 AND trim(part_no, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288)) = part_no),
    part_name   TEXT,
    quantity    INTEGER NOT NULL CHECK(typeof(quantity) = 'integer' AND quantity BETWEEN 1 AND 9007199254740991),
    due_date    DATE,
    priority    TEXT NOT NULL CHECK(priority IN ('normal', 'urgent', 'critical')),
    PRIMARY KEY (version, batch_ref),
    UNIQUE (version, batch_id),
    FOREIGN KEY (version) REFERENCES ScheduleHistory(version),
    FOREIGN KEY (batch_ref) REFERENCES WorkbenchEntityRefs(ref)
);
CREATE TABLE ScheduleDeferredOperations (
    version         INTEGER NOT NULL,
    operation_ref   TEXT NOT NULL,
    op_code         TEXT NOT NULL CHECK(typeof(op_code) = 'text' AND length(op_code) > 0 AND instr(op_code, char(0)) = 0 AND trim(op_code, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288)) = op_code),
    batch_ref       TEXT NOT NULL,
    batch_id        TEXT NOT NULL,
    seq             INTEGER NOT NULL CHECK(typeof(seq) = 'integer' AND seq BETWEEN 1 AND 9007199254740991),
    piece_id        TEXT CHECK(piece_id IS NULL OR (typeof(piece_id) = 'text' AND length(piece_id) > 0 AND instr(piece_id, char(0)) = 0 AND trim(piece_id, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288)) = piece_id)),
    op_type_name    TEXT NOT NULL,
    op_type_ref     TEXT,
    op_type_label   TEXT,
    source          TEXT NOT NULL CHECK(source IN ('internal', 'external')),
    setup_us        INTEGER CHECK(setup_us IS NULL OR (typeof(setup_us) = 'integer' AND setup_us BETWEEN 0 AND 900000000000000)),
    unit_us         INTEGER CHECK(unit_us IS NULL OR (typeof(unit_us) = 'integer' AND unit_us BETWEEN 0 AND 900000000000000)),
    ext_us          INTEGER CHECK(ext_us IS NULL OR (typeof(ext_us) = 'integer' AND ext_us BETWEEN 1 AND 3153600000000000)),
    quantity        INTEGER,
    batch_quantity  INTEGER,
    quantity_basis  TEXT NOT NULL CHECK(quantity_basis IN ('run_admission', 'trial_creation')),
    quantity_reason TEXT,
    supplier_id     TEXT,
    supplier_ref    TEXT,
    supplier_label  TEXT,
    reason          TEXT NOT NULL CHECK(reason IN ('material_not_ready', 'material_after_window')),
    CHECK ((source = 'internal' AND setup_us IS NOT NULL AND unit_us IS NOT NULL) OR source = 'external'),
    PRIMARY KEY (version, operation_ref),
    FOREIGN KEY (operation_ref) REFERENCES WorkbenchPlanSourceRefs(ref),
    FOREIGN KEY (version, batch_ref) REFERENCES ScheduleVersionBatches(version, batch_ref)
);
CREATE INDEX idx_schedule_deferred_version_batch ON ScheduleDeferredOperations(version, batch_ref);
CREATE TABLE ScheduleBatchWithdrawals (
    version             INTEGER NOT NULL,
    batch_ref           TEXT NOT NULL,
    batch_id            TEXT NOT NULL,
    withdrawn_at        TEXT NOT NULL,
    local_operator      TEXT NOT NULL CHECK(typeof(local_operator) = 'text' AND instr(local_operator, char(0)) = 0 AND length(trim(local_operator, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288))) > 0),
    declared_operator   TEXT NOT NULL CHECK(typeof(declared_operator) = 'text' AND instr(declared_operator, char(0)) = 0 AND length(trim(declared_operator, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288))) > 0),
    reason              TEXT NOT NULL CHECK(typeof(reason) = 'text' AND instr(reason, char(0)) = 0 AND length(trim(reason, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288))) > 0),
    request_key         TEXT NOT NULL UNIQUE,
    PRIMARY KEY (version, batch_ref),
    FOREIGN KEY (version, batch_ref) REFERENCES ScheduleVersionBatches(version, batch_ref),
    FOREIGN KEY (request_key) REFERENCES WorkbenchCommandReceipts(request_key) DEFERRABLE INITIALLY DEFERRED
);
CREATE TRIGGER wb_schedule_withdrawals_no_update BEFORE UPDATE ON ScheduleBatchWithdrawals BEGIN SELECT RAISE(ABORT, 'schedule withdrawals are permanent'); END;
CREATE TRIGGER wb_schedule_withdrawals_no_delete BEFORE DELETE ON ScheduleBatchWithdrawals BEGIN SELECT RAISE(ABORT, 'schedule withdrawals are permanent'); END;
CREATE TABLE ScheduleFrozenSegments (
    version        INTEGER NOT NULL,
    operation_ref  TEXT NOT NULL,
    segment_index  INTEGER NOT NULL CHECK(typeof(segment_index) = 'integer' AND segment_index BETWEEN 0 AND 9007199254740991),
    start_us       INTEGER NOT NULL CHECK(typeof(start_us) = 'integer' AND start_us BETWEEN -62135596800000000 AND 253402300799999999),
    end_us         INTEGER NOT NULL CHECK(typeof(end_us) = 'integer' AND end_us BETWEEN -62135596800000000 AND 253402300799999999),
    machine_ref    TEXT NOT NULL CHECK(length(machine_ref) = 48 AND machine_ref NOT GLOB '*[^0-9a-f]*'),
    machine_label  TEXT NOT NULL,
    operator_ref   TEXT NOT NULL CHECK(length(operator_ref) = 48 AND operator_ref NOT GLOB '*[^0-9a-f]*'),
    operator_label TEXT NOT NULL,
    report_ref     TEXT NOT NULL CHECK(length(report_ref) = 48 AND report_ref NOT GLOB '*[^0-9a-f]*'),
    CHECK (start_us < end_us),
    PRIMARY KEY (version, operation_ref, segment_index),
    FOREIGN KEY (version, operation_ref) REFERENCES Schedule(version, operation_ref)
);
CREATE INDEX idx_schedule_frozen_segments_version_span ON ScheduleFrozenSegments(version, end_us, start_us);
CREATE TABLE ScheduleVersionRelations (
    version                INTEGER PRIMARY KEY NOT NULL,
    predecessor_refs_json  TEXT NOT NULL,
    FOREIGN KEY (version) REFERENCES ScheduleHistory(version)
);
CREATE TABLE ScheduleCriticalChain (
    version                  INTEGER PRIMARY KEY NOT NULL,
    critical_task_refs_json  TEXT NOT NULL,
    critical_edges_json      TEXT NOT NULL,
    FOREIGN KEY (version) REFERENCES ScheduleHistory(version)
);
CREATE TABLE WorkbenchExecutionLedgerClock (
            singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
            next_report_no INTEGER NOT NULL CHECK(typeof(next_report_no) = 'integer' AND next_report_no > 0)
        );
CREATE TABLE WorkbenchProductionReports (
            report_ref TEXT NOT NULL CHECK(length(report_ref) = 48 AND report_ref NOT GLOB '*[^0-9a-f]*') PRIMARY KEY,
            report_no TEXT NOT NULL UNIQUE CHECK(length(report_no) BETWEEN 1 AND 64),
            report_no_generated INTEGER NOT NULL CHECK(report_no_generated IN (0, 1)),
            operation_ref TEXT NOT NULL,
            recorded_against_task_ref TEXT NOT NULL CHECK(length(recorded_against_task_ref) = 48 AND recorded_against_task_ref NOT GLOB '*[^0-9a-f]*'),
            recorded_against_plan_ref TEXT NOT NULL,
            source TEXT NOT NULL CHECK(source IN ('manual', 'excel')),
            recorded_at TEXT NOT NULL,
            current_revision_ref TEXT,
            revision_count INTEGER NOT NULL DEFAULT 1 CHECK(typeof(revision_count) = 'integer' AND revision_count BETWEEN 1 AND 9007199254740991),
            voided INTEGER NOT NULL DEFAULT 0 CHECK(voided IN (0, 1)),
            actual_start TEXT,
            actual_end TEXT,
            completed_quantity INTEGER CHECK(completed_quantity IS NULL OR (typeof(completed_quantity) = 'integer' AND completed_quantity BETWEEN 0 AND 9007199254740991)),
            effective_processing_hours TEXT,
            actual_machine_ref TEXT,
            actual_operator_ref TEXT,
            remark TEXT NOT NULL DEFAULT '',
            current_local_operator TEXT NOT NULL DEFAULT '',
            current_declared_operator TEXT NOT NULL DEFAULT '',
            temporary_cover INTEGER NOT NULL DEFAULT 0 CHECK(temporary_cover IN (0, 1)),
            FOREIGN KEY(operation_ref) REFERENCES WorkbenchPlanSourceRefs(ref),
            FOREIGN KEY(recorded_against_plan_ref) REFERENCES ScheduleHistory(plan_ref)
        );
CREATE TABLE WorkbenchProductionReportRevisions (
            revision_ref TEXT NOT NULL CHECK(length(revision_ref) = 48 AND revision_ref NOT GLOB '*[^0-9a-f]*') PRIMARY KEY,
            report_ref TEXT NOT NULL, sequence INTEGER NOT NULL CHECK(typeof(sequence) = 'integer' AND sequence BETWEEN 1 AND 9007199254740991),
            previous_revision_ref TEXT, action TEXT NOT NULL CHECK(action IN ('create', 'supplement', 'correct')),
            values_json TEXT NOT NULL, reason TEXT NOT NULL,
            local_operator TEXT NOT NULL CHECK(typeof(local_operator) = 'text' AND instr(local_operator, char(0)) = 0 AND length(trim(local_operator, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288))) > 0),
            declared_operator TEXT NOT NULL, recorded_at TEXT NOT NULL,
            request_key TEXT NOT NULL,
            temporary_cover INTEGER NOT NULL DEFAULT 0 CHECK(temporary_cover IN (0, 1)),
            UNIQUE(report_ref, sequence), UNIQUE(previous_revision_ref),
            FOREIGN KEY(report_ref) REFERENCES WorkbenchProductionReports(report_ref),
            FOREIGN KEY(previous_revision_ref) REFERENCES WorkbenchProductionReportRevisions(revision_ref),
            FOREIGN KEY(request_key) REFERENCES WorkbenchCommandReceipts(request_key) DEFERRABLE INITIALLY DEFERRED
        );
CREATE TABLE OperationExecutionStates (
            operation_ref TEXT NOT NULL CHECK(length(operation_ref) = 48 AND operation_ref NOT GLOB '*[^0-9a-f]*') PRIMARY KEY,
            active_report_count INTEGER NOT NULL CHECK(typeof(active_report_count) = 'integer' AND active_report_count BETWEEN 0 AND 9007199254740991),
            known_completed_quantity INTEGER NOT NULL CHECK(typeof(known_completed_quantity) = 'integer' AND known_completed_quantity >= 0),
            unknown_quantity_count INTEGER NOT NULL CHECK(typeof(unknown_quantity_count) = 'integer' AND unknown_quantity_count BETWEEN 0 AND 9007199254740991),
            internal_complete_flag INTEGER NOT NULL CHECK(internal_complete_flag IN (0, 1)),
            external_complete_flag INTEGER NOT NULL CHECK(external_complete_flag IN (0, 1)),
            any_actual_end INTEGER NOT NULL CHECK(any_actual_end IN (0, 1)),
            first_actual_start TEXT,
            max_actual_end TEXT,
            known_effective_hours_text TEXT,
            unknown_hour_count INTEGER NOT NULL CHECK(typeof(unknown_hour_count) = 'integer' AND unknown_hour_count BETWEEN 0 AND 9007199254740991),
            FOREIGN KEY(operation_ref) REFERENCES WorkbenchPlanSourceRefs(ref)
        );
CREATE INDEX idx_wb_execution_reports_operation ON WorkbenchProductionReports(operation_ref, recorded_at, report_ref);
CREATE INDEX idx_wb_exec_reports_active_op ON WorkbenchProductionReports(operation_ref, recorded_at, report_no) WHERE voided = 0;
CREATE INDEX idx_wb_exec_reports_active_machine ON WorkbenchProductionReports(actual_machine_ref, operation_ref) WHERE voided = 0 AND actual_machine_ref IS NOT NULL;
CREATE INDEX idx_wb_exec_reports_active_operator ON WorkbenchProductionReports(actual_operator_ref, operation_ref) WHERE voided = 0 AND actual_operator_ref IS NOT NULL;
CREATE INDEX idx_wb_execution_revisions_request ON WorkbenchProductionReportRevisions(request_key);
CREATE INDEX idx_wb_execution_resource_history ON WorkbenchEntityRefs(kind, entity_key);
CREATE TRIGGER wb_execution_reports_identity_immutable BEFORE UPDATE ON WorkbenchProductionReports
            WHEN NEW.report_ref IS NOT OLD.report_ref
              OR NEW.report_no IS NOT OLD.report_no
              OR NEW.report_no_generated IS NOT OLD.report_no_generated
              OR NEW.operation_ref IS NOT OLD.operation_ref
              OR NEW.recorded_against_task_ref IS NOT OLD.recorded_against_task_ref
              OR NEW.recorded_against_plan_ref IS NOT OLD.recorded_against_plan_ref
              OR NEW.source IS NOT OLD.source
              OR NEW.recorded_at IS NOT OLD.recorded_at
            BEGIN SELECT RAISE(ABORT, 'execution report identity is immutable'); END;
CREATE TRIGGER wb_execution_reports_no_delete BEFORE DELETE ON WorkbenchProductionReports BEGIN SELECT RAISE(ABORT, 'execution ledger is append-only'); END;
CREATE TRIGGER wb_execution_revisions_no_update BEFORE UPDATE ON WorkbenchProductionReportRevisions BEGIN SELECT RAISE(ABORT, 'execution ledger is append-only'); END;
CREATE TRIGGER wb_execution_revisions_no_delete BEFORE DELETE ON WorkbenchProductionReportRevisions BEGIN SELECT RAISE(ABORT, 'execution ledger is append-only'); END;
CREATE TABLE WorkbenchProductionReportVoids (
            void_fact_ref TEXT PRIMARY KEY NOT NULL CHECK(length(void_fact_ref)=48 AND void_fact_ref NOT GLOB '*[^0-9a-f]*'),
            report_ref TEXT NOT NULL UNIQUE,
            original_revision_ref TEXT NOT NULL UNIQUE,
            reason TEXT NOT NULL CHECK(length(trim(reason)) BETWEEN 1 AND 2000),
            local_operator TEXT NOT NULL CHECK(typeof(local_operator) = 'text' AND instr(local_operator, char(0)) = 0 AND length(trim(local_operator, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288))) > 0),
            declared_operator TEXT NOT NULL, recorded_at TEXT NOT NULL,
            request_key TEXT NOT NULL UNIQUE,
            FOREIGN KEY(report_ref) REFERENCES WorkbenchProductionReports(report_ref),
            FOREIGN KEY(original_revision_ref) REFERENCES WorkbenchProductionReportRevisions(revision_ref),
            FOREIGN KEY(request_key) REFERENCES WorkbenchCommandReceipts(request_key) DEFERRABLE INITIALLY DEFERRED
        );
CREATE TRIGGER wb_execution_voids_current_revision BEFORE INSERT ON WorkbenchProductionReportVoids
            WHEN NOT EXISTS (SELECT 1 FROM WorkbenchProductionReportRevisions r
                WHERE r.report_ref=NEW.report_ref AND r.revision_ref=NEW.original_revision_ref
                AND NOT EXISTS (SELECT 1 FROM WorkbenchProductionReportRevisions later
                    WHERE later.report_ref=r.report_ref AND later.sequence>r.sequence))
            BEGIN SELECT RAISE(ABORT, 'report void requires current revision'); END;
CREATE TRIGGER wb_execution_voided_no_revision BEFORE INSERT ON WorkbenchProductionReportRevisions
            WHEN EXISTS (SELECT 1 FROM WorkbenchProductionReportVoids v WHERE v.report_ref=NEW.report_ref)
            BEGIN SELECT RAISE(ABORT, 'voided report cannot be revised'); END;
CREATE TRIGGER wb_execution_voids_no_update BEFORE UPDATE ON WorkbenchProductionReportVoids BEGIN SELECT RAISE(ABORT, 'execution ledger is append-only'); END;
CREATE TRIGGER wb_execution_voids_no_delete BEFORE DELETE ON WorkbenchProductionReportVoids BEGIN SELECT RAISE(ABORT, 'execution ledger is append-only'); END;
CREATE TABLE OperationExecutionPauses (
            pause_ref TEXT NOT NULL CHECK(length(pause_ref) = 48 AND pause_ref NOT GLOB '*[^0-9a-f]*') PRIMARY KEY,
            operation_ref TEXT NOT NULL,
            paused_at TEXT NOT NULL,
            reason TEXT NOT NULL CHECK(typeof(reason) = 'text' AND instr(reason, char(0)) = 0 AND length(trim(reason, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288))) > 0),
            local_operator TEXT NOT NULL CHECK(typeof(local_operator) = 'text' AND instr(local_operator, char(0)) = 0 AND length(trim(local_operator, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288))) > 0),
            declared_operator TEXT NOT NULL CHECK(typeof(declared_operator) = 'text' AND instr(declared_operator, char(0)) = 0 AND length(trim(declared_operator, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288))) > 0),
            closed_at TEXT,
            closed_kind TEXT CHECK(closed_kind IS NULL OR closed_kind IN ('resumed', 'completed', 'cancelled')),
            request_key TEXT NOT NULL UNIQUE,
            CHECK((closed_kind IS NULL) = (closed_at IS NULL)),
            FOREIGN KEY(operation_ref) REFERENCES WorkbenchPlanSourceRefs(ref),
            FOREIGN KEY(request_key) REFERENCES WorkbenchCommandReceipts(request_key) DEFERRABLE INITIALLY DEFERRED
        );
CREATE UNIQUE INDEX idx_op_exec_pauses_open ON OperationExecutionPauses(operation_ref) WHERE closed_kind IS NULL;
CREATE TRIGGER wb_op_exec_pauses_identity_immutable BEFORE UPDATE ON OperationExecutionPauses WHEN NEW.pause_ref IS NOT OLD.pause_ref OR NEW.operation_ref IS NOT OLD.operation_ref OR NEW.paused_at IS NOT OLD.paused_at OR NEW.reason IS NOT OLD.reason OR NEW.local_operator IS NOT OLD.local_operator OR NEW.declared_operator IS NOT OLD.declared_operator OR NEW.request_key IS NOT OLD.request_key BEGIN SELECT RAISE(ABORT, 'execution pause identity is immutable'); END;
CREATE TRIGGER wb_op_exec_pauses_no_delete BEFORE DELETE ON OperationExecutionPauses BEGIN SELECT RAISE(ABORT, 'execution pause is permanent'); END;
CREATE TABLE OperationFinishEstimates (
            operation_ref TEXT PRIMARY KEY NOT NULL,
            estimated_finish_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            local_operator TEXT NOT NULL CHECK(typeof(local_operator) = 'text' AND instr(local_operator, char(0)) = 0 AND length(trim(local_operator, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288))) > 0),
            declared_operator TEXT NOT NULL CHECK(typeof(declared_operator) = 'text' AND instr(declared_operator, char(0)) = 0 AND length(trim(declared_operator, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288))) > 0),
            request_key TEXT NOT NULL UNIQUE,
            FOREIGN KEY(operation_ref) REFERENCES WorkbenchPlanSourceRefs(ref),
            FOREIGN KEY(request_key) REFERENCES WorkbenchCommandReceipts(request_key) DEFERRABLE INITIALLY DEFERRED
        );
CREATE TABLE WorkbenchRunJobs (
            run_ref TEXT NOT NULL CHECK(length(run_ref)=48 AND run_ref NOT GLOB '*[^0-9a-f]*') PRIMARY KEY, request_key TEXT NOT NULL UNIQUE,
            input_ref TEXT NOT NULL, normalized_input_json TEXT NOT NULL,
            revisions_json TEXT NOT NULL, conditions_archive_json TEXT NOT NULL,
            execution_json TEXT NOT NULL, dispositions_json TEXT NOT NULL,
            accepted_at TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('queued', 'running', 'complete', 'partial', 'failed', 'interrupted')),
            executor_ref TEXT, started_at TEXT, finished_at TEXT, error_json TEXT,
            CHECK((state='queued' AND executor_ref IS NULL
                   AND started_at IS NULL AND finished_at IS NULL)
               OR (state='running' AND executor_ref IS NOT NULL
                   AND started_at IS NOT NULL AND finished_at IS NULL)
               OR (state IN ('complete', 'partial', 'failed', 'interrupted') AND finished_at IS NOT NULL)),
            FOREIGN KEY(request_key) REFERENCES WorkbenchCommandReceipts(request_key) DEFERRABLE INITIALLY DEFERRED
        );
CREATE TABLE WorkbenchRunReceipts (
            receipt_ref TEXT NOT NULL CHECK(length(receipt_ref)=48 AND receipt_ref NOT GLOB '*[^0-9a-f]*') PRIMARY KEY, run_ref TEXT NOT NULL UNIQUE,
            state TEXT NOT NULL CHECK(state IN ('complete', 'partial', 'failed', 'interrupted')),
            result_json TEXT NOT NULL, recorded_at TEXT NOT NULL,
            FOREIGN KEY(run_ref) REFERENCES WorkbenchRunJobs(run_ref)
        );
CREATE TABLE WorkbenchRunCandidates (
            candidate_ref TEXT NOT NULL CHECK(length(candidate_ref)=48 AND candidate_ref NOT GLOB '*[^0-9a-f]*') PRIMARY KEY, run_ref TEXT NOT NULL, candidate_key TEXT NOT NULL,
            sequence INTEGER NOT NULL CHECK(typeof(sequence)='integer' AND sequence>=0),
            task_count INTEGER NOT NULL CHECK(typeof(task_count)='integer' AND task_count>=0),
            artifact_json TEXT NOT NULL, strategy_role TEXT CHECK(strategy_role IS NULL OR strategy_role IN ('insert_only', 'rush_minimal_shift', 'global_reoptimize')),
            UNIQUE(run_ref,candidate_key), UNIQUE(run_ref,sequence),
            FOREIGN KEY(run_ref) REFERENCES WorkbenchRunJobs(run_ref)
        );
CREATE TABLE WorkbenchRunCandidateTasks (
            row_ref TEXT NOT NULL CHECK(length(row_ref)=48 AND row_ref NOT GLOB '*[^0-9a-f]*') PRIMARY KEY,
            candidate_ref TEXT NOT NULL,
            operation_ref TEXT NOT NULL,
            ordinal INTEGER NOT NULL CHECK(typeof(ordinal)='integer' AND ordinal>=0),
            op_id INTEGER NOT NULL,
            source TEXT NOT NULL CHECK(source IN ('internal', 'external')),
            machine_id TEXT,
            operator_id TEXT,
            start_us INTEGER NOT NULL CHECK(typeof(start_us) = 'integer' AND start_us BETWEEN -62135596800000000 AND 253402300799999999),
            end_us INTEGER NOT NULL CHECK(typeof(end_us) = 'integer' AND end_us BETWEEN -62135596800000000 AND 253402300799999999),
            retention_reason TEXT NOT NULL CHECK(retention_reason IN ('none', 'report_protected', 'group_derived', 'wip_continuation', 'hold_window', 'batch_pinned', 'baseline_fill')),
            CHECK(start_us <= end_us),
            UNIQUE(candidate_ref, ordinal),
            UNIQUE(candidate_ref, operation_ref),
            FOREIGN KEY(candidate_ref) REFERENCES WorkbenchRunCandidates(candidate_ref),
            FOREIGN KEY(operation_ref) REFERENCES WorkbenchPlanSourceRefs(ref)
        );
CREATE INDEX idx_wb_run_state ON WorkbenchRunJobs(state,accepted_at,run_ref);
CREATE TRIGGER wb_runjobs_no_delete BEFORE DELETE ON WorkbenchRunJobs BEGIN SELECT RAISE(ABORT,'run ledger is permanent'); END;
CREATE TRIGGER wb_runreceipts_no_update BEFORE UPDATE ON WorkbenchRunReceipts BEGIN SELECT RAISE(ABORT,'run ledger is permanent'); END;
CREATE TRIGGER wb_runreceipts_no_delete BEFORE DELETE ON WorkbenchRunReceipts BEGIN SELECT RAISE(ABORT,'run ledger is permanent'); END;
CREATE TRIGGER wb_runcandidates_no_update BEFORE UPDATE ON WorkbenchRunCandidates BEGIN SELECT RAISE(ABORT,'run ledger is permanent'); END;
CREATE TRIGGER wb_runcandidates_no_delete BEFORE DELETE ON WorkbenchRunCandidates BEGIN SELECT RAISE(ABORT,'run ledger is permanent'); END;
CREATE TRIGGER wb_runcandidatetasks_no_update BEFORE UPDATE ON WorkbenchRunCandidateTasks BEGIN SELECT RAISE(ABORT,'run ledger is permanent'); END;
CREATE TRIGGER wb_runcandidatetasks_no_delete BEFORE DELETE ON WorkbenchRunCandidateTasks BEGIN SELECT RAISE(ABORT,'run ledger is permanent'); END;
CREATE TRIGGER wb_run_admission_immutable
        BEFORE UPDATE OF run_ref, request_key, input_ref, normalized_input_json, revisions_json, conditions_archive_json, execution_json, dispositions_json, accepted_at ON WorkbenchRunJobs WHEN NEW.run_ref IS NOT OLD.run_ref OR NEW.request_key IS NOT OLD.request_key OR NEW.input_ref IS NOT OLD.input_ref OR NEW.normalized_input_json IS NOT OLD.normalized_input_json OR NEW.revisions_json IS NOT OLD.revisions_json OR NEW.conditions_archive_json IS NOT OLD.conditions_archive_json OR NEW.execution_json IS NOT OLD.execution_json OR NEW.dispositions_json IS NOT OLD.dispositions_json OR NEW.accepted_at IS NOT OLD.accepted_at
        BEGIN SELECT RAISE(ABORT,'run admission is immutable'); END;
CREATE TRIGGER wb_run_state_transition
        BEFORE UPDATE ON WorkbenchRunJobs WHEN
        OLD.state IN ('complete', 'partial', 'failed', 'interrupted') OR
        NOT (NEW.state=OLD.state
             OR (OLD.state='queued' AND NEW.state IN ('running', 'interrupted'))
             OR (OLD.state='running' AND NEW.state IN ('complete', 'partial', 'failed', 'interrupted')))
        BEGIN SELECT RAISE(ABORT,'invalid run transition'); END;
CREATE TABLE WorkbenchRunDecisionReadModels (
            run_ref TEXT NOT NULL CHECK(length(run_ref)=48 AND run_ref NOT GLOB '*[^0-9a-f]*') PRIMARY KEY,
            scope_json TEXT NOT NULL, header_json TEXT,
            context_json TEXT NOT NULL, memberships_json TEXT NOT NULL,
            calendar_json TEXT NOT NULL, official_json TEXT NOT NULL,
            official_arrangements_json TEXT NOT NULL, official_occupancy_json TEXT NOT NULL,
            process_json TEXT, actual_background_json TEXT,
            CHECK((header_json IS NULL AND process_json IS NULL AND actual_background_json IS NULL)
                OR header_json IS NOT NULL),
            FOREIGN KEY(run_ref) REFERENCES WorkbenchRunJobs(run_ref));
CREATE TABLE WorkbenchRunCandidateReadModels (
            candidate_ref TEXT NOT NULL CHECK(length(candidate_ref)=48 AND candidate_ref NOT GLOB '*[^0-9a-f]*') PRIMARY KEY, run_ref TEXT NOT NULL,
            summary_json TEXT NOT NULL, preparation_json TEXT NOT NULL,
            completion_json TEXT NOT NULL, arrangements_json TEXT NOT NULL, occupancy_json TEXT NOT NULL,
            FOREIGN KEY(candidate_ref) REFERENCES WorkbenchRunCandidates(candidate_ref),
            FOREIGN KEY(run_ref) REFERENCES WorkbenchRunJobs(run_ref));
CREATE TABLE WorkbenchRunSideBatches (
            run_ref TEXT NOT NULL CHECK(length(run_ref)=48 AND run_ref NOT GLOB '*[^0-9a-f]*'),
            side_key TEXT NOT NULL,
            batch_ref TEXT NOT NULL,
            batch_label TEXT,
            is_overdue INTEGER,
            finish_us INTEGER CHECK(finish_us IS NULL OR (typeof(finish_us) = 'integer' AND finish_us BETWEEN -62135596800000000 AND 253402300799999999)),
            status TEXT NOT NULL,
            deferred_count INTEGER NOT NULL,
            unplanned_count INTEGER NOT NULL,
            detail_json TEXT NOT NULL,
            PRIMARY KEY(run_ref, side_key, batch_ref),
            FOREIGN KEY(run_ref) REFERENCES WorkbenchRunJobs(run_ref));
CREATE TABLE WorkbenchRunOperationCatalog (
            run_ref TEXT NOT NULL CHECK(length(run_ref)=48 AND run_ref NOT GLOB '*[^0-9a-f]*'),
            operation_ref TEXT NOT NULL,
            batch_ref TEXT,
            batch_label TEXT,
            sequence INTEGER NOT NULL CHECK(typeof(sequence) = 'integer' AND sequence BETWEEN 1 AND 9007199254740991),
            saved_machine_ref TEXT,
            label_json TEXT NOT NULL,
            PRIMARY KEY(run_ref, operation_ref),
            FOREIGN KEY(run_ref) REFERENCES WorkbenchRunJobs(run_ref));
CREATE TABLE WorkbenchRunSideOperations (
            run_ref TEXT NOT NULL CHECK(length(run_ref)=48 AND run_ref NOT GLOB '*[^0-9a-f]*'),
            side_key TEXT NOT NULL,
            operation_ref TEXT NOT NULL,
            arranged INTEGER NOT NULL CHECK(arranged IN (0, 1)),
            deferred INTEGER NOT NULL CHECK(deferred IN (0, 1)),
            allocation_state TEXT NOT NULL,
            is_remaining INTEGER NOT NULL CHECK(is_remaining IN (0, 1)),
            start_us INTEGER CHECK(start_us IS NULL OR (typeof(start_us) = 'integer' AND start_us BETWEEN -62135596800000000 AND 253402300799999999)),
            end_us INTEGER CHECK(end_us IS NULL OR (typeof(end_us) = 'integer' AND end_us BETWEEN -62135596800000000 AND 253402300799999999)),
            machine_identity TEXT,
            operator_identity TEXT,
            supplier_identity TEXT,
            source TEXT CHECK(source IS NULL OR source IN ('internal', 'external')),
            resource_refs_json TEXT NOT NULL,
            setup_us INTEGER CHECK(setup_us IS NULL OR (typeof(setup_us) = 'integer' AND setup_us BETWEEN 0 AND 900000000000000)),
            required_us INTEGER CHECK(required_us IS NULL OR (typeof(required_us) = 'integer' AND required_us BETWEEN 0 AND 900000000000000)),
            arrangement_json TEXT,
            preparation_json TEXT NOT NULL,
            PRIMARY KEY(run_ref, side_key, operation_ref),
            FOREIGN KEY(run_ref) REFERENCES WorkbenchRunJobs(run_ref));
CREATE TABLE WorkbenchRunCatalogMachines (
            run_ref TEXT NOT NULL CHECK(length(run_ref)=48 AND run_ref NOT GLOB '*[^0-9a-f]*'),
            machine_ref TEXT NOT NULL,
            label TEXT,
            PRIMARY KEY(run_ref, machine_ref),
            FOREIGN KEY(run_ref) REFERENCES WorkbenchRunJobs(run_ref));
CREATE INDEX idx_wb_run_input ON WorkbenchRunJobs(input_ref);
CREATE INDEX idx_wb_run_candidate_model_run ON WorkbenchRunCandidateReadModels(run_ref,candidate_ref);
CREATE INDEX idx_wb_run_accepted ON WorkbenchRunJobs(accepted_at,run_ref);
CREATE INDEX idx_wb_run_op_cat_batch ON WorkbenchRunOperationCatalog(run_ref, batch_ref);
CREATE INDEX idx_wb_run_side_ops_alloc ON WorkbenchRunSideOperations(run_ref, side_key, allocation_state);
CREATE TRIGGER wb_rundecisionreadmodels_no_delete BEFORE DELETE ON WorkbenchRunDecisionReadModels BEGIN SELECT RAISE(ABORT,'run read model is permanent'); END;
CREATE TRIGGER wb_runcandidatereadmodels_no_update BEFORE UPDATE ON WorkbenchRunCandidateReadModels BEGIN SELECT RAISE(ABORT,'run read model is permanent'); END;
CREATE TRIGGER wb_runcandidatereadmodels_no_delete BEFORE DELETE ON WorkbenchRunCandidateReadModels BEGIN SELECT RAISE(ABORT,'run read model is permanent'); END;
CREATE TRIGGER wb_runsidebatches_no_update BEFORE UPDATE ON WorkbenchRunSideBatches BEGIN SELECT RAISE(ABORT,'run read model is permanent'); END;
CREATE TRIGGER wb_runsidebatches_no_delete BEFORE DELETE ON WorkbenchRunSideBatches BEGIN SELECT RAISE(ABORT,'run read model is permanent'); END;
CREATE TRIGGER wb_runoperationcatalog_no_update BEFORE UPDATE ON WorkbenchRunOperationCatalog BEGIN SELECT RAISE(ABORT,'run read model is permanent'); END;
CREATE TRIGGER wb_runoperationcatalog_no_delete BEFORE DELETE ON WorkbenchRunOperationCatalog BEGIN SELECT RAISE(ABORT,'run read model is permanent'); END;
CREATE TRIGGER wb_runsideoperations_no_update BEFORE UPDATE ON WorkbenchRunSideOperations BEGIN SELECT RAISE(ABORT,'run read model is permanent'); END;
CREATE TRIGGER wb_runsideoperations_no_delete BEFORE DELETE ON WorkbenchRunSideOperations BEGIN SELECT RAISE(ABORT,'run read model is permanent'); END;
CREATE TRIGGER wb_runcatalogmachines_no_update BEFORE UPDATE ON WorkbenchRunCatalogMachines BEGIN SELECT RAISE(ABORT,'run read model is permanent'); END;
CREATE TRIGGER wb_runcatalogmachines_no_delete BEFORE DELETE ON WorkbenchRunCatalogMachines BEGIN SELECT RAISE(ABORT,'run read model is permanent'); END;
CREATE TRIGGER wb_rundecisionreadmodels_finish_once
        BEFORE UPDATE ON WorkbenchRunDecisionReadModels WHEN OLD.header_json IS NOT NULL OR NEW.header_json IS NULL OR NEW.run_ref IS NOT OLD.run_ref OR NEW.scope_json IS NOT OLD.scope_json OR NEW.calendar_json IS NOT OLD.calendar_json OR NEW.official_arrangements_json IS NOT OLD.official_arrangements_json OR NEW.official_occupancy_json IS NOT OLD.official_occupancy_json
        BEGIN SELECT RAISE(ABORT,'run read model is permanent'); END;
CREATE TABLE WorkbenchPlanImpacts (
            target_kind TEXT NOT NULL CHECK(target_kind IN ('run_candidate', 'trial_scenario')),
            target_ref TEXT NOT NULL,
            reference_kind TEXT NOT NULL CHECK(reference_kind IN ('official_plan', 'run_candidate', 'trial_scenario', 'none')),
            reference_ref TEXT NOT NULL DEFAULT '',
            batch_ref TEXT NOT NULL,
            batch_id TEXT NOT NULL,
            plan_code TEXT,
            part_no TEXT NOT NULL,
            part_name TEXT,
            due_date TEXT,
            is_pinned INTEGER NOT NULL CHECK(is_pinned IN (0, 1)),
            color_tier TEXT NOT NULL CHECK(color_tier IN ('red', 'orange', 'yellow', 'green', 'neutral')),
            old_finish_at TEXT,
            new_finish_at TEXT,
            shift_us INTEGER CHECK(shift_us IS NULL OR (typeof(shift_us) = 'integer' AND shift_us BETWEEN -315537897599999999 AND 315537897599999999)),
            slack_us INTEGER CHECK(slack_us IS NULL OR (typeof(slack_us) = 'integer' AND slack_us BETWEEN -315537897599999999 AND 315537897599999999)),
            machine_change_count INTEGER NOT NULL DEFAULT 0 CHECK(typeof(machine_change_count) = 'integer' AND machine_change_count BETWEEN 0 AND 9007199254740991),
            attribution_kind TEXT,
            reason_code TEXT,
            details_json TEXT NOT NULL,
            PRIMARY KEY (target_kind, target_ref, reference_kind, reference_ref, batch_ref),
            CHECK((reference_kind = 'none') = (reference_ref = '')),
            FOREIGN KEY(batch_ref) REFERENCES WorkbenchEntityRefs(ref)
        );
CREATE TABLE WorkbenchTemplateLineageOrigins (
            lineage_ref TEXT NOT NULL CHECK(length(lineage_ref)=48 AND lineage_ref NOT GLOB '*[^0-9a-f]*') PRIMARY KEY,
            operation_ref TEXT NOT NULL UNIQUE,
            template_operation_ref TEXT NOT NULL,
            template_revision INTEGER NOT NULL CHECK(typeof(template_revision)='integer' AND template_revision>0),
            source_eligible INTEGER NOT NULL CHECK(source_eligible IN (0, 1)),
            instance_modified INTEGER NOT NULL DEFAULT 0 CHECK(instance_modified IN (0, 1)),
            FOREIGN KEY(operation_ref) REFERENCES WorkbenchPlanSourceRefs(ref),
            FOREIGN KEY(template_operation_ref) REFERENCES WorkbenchEntityRefs(ref)
        );
CREATE INDEX idx_wb_lineage_template_revision ON WorkbenchTemplateLineageOrigins(template_operation_ref,template_revision);
CREATE TRIGGER wb_lineage_operation_update BEFORE UPDATE ON BatchOperations WHEN OLD.supplier_id IS NOT NEW.supplier_id OR OLD.setup_us IS NOT NEW.setup_us OR OLD.unit_us IS NOT NEW.unit_us OR OLD.ext_us IS NOT NEW.ext_us BEGIN UPDATE WorkbenchTemplateLineageOrigins SET instance_modified=1 WHERE operation_ref=(SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=CAST(OLD.id AS TEXT)) AND instance_modified=0; END;
CREATE TRIGGER wb_lineage_batch_change AFTER UPDATE ON Batches WHEN OLD.quantity IS NOT NEW.quantity BEGIN UPDATE WorkbenchTemplateLineageOrigins SET instance_modified=1 WHERE instance_modified=0 AND operation_ref IN (SELECT r.ref FROM BatchOperations o JOIN WorkbenchPlanSourceRefs r ON r.active=1 AND r.source_key=CAST(o.id AS TEXT) WHERE o.batch_id=NEW.batch_id); END;
CREATE TRIGGER wb_lineage_origin_no_update BEFORE UPDATE ON WorkbenchTemplateLineageOrigins WHEN NEW.lineage_ref IS NOT OLD.lineage_ref OR NEW.operation_ref IS NOT OLD.operation_ref OR NEW.template_operation_ref IS NOT OLD.template_operation_ref OR NEW.template_revision IS NOT OLD.template_revision OR NEW.source_eligible IS NOT OLD.source_eligible OR OLD.instance_modified != 0 OR NEW.instance_modified != 1 BEGIN SELECT RAISE(ABORT,'template lineage is append-only'); END;
CREATE TRIGGER wb_lineage_origin_no_delete BEFORE DELETE ON WorkbenchTemplateLineageOrigins BEGIN SELECT RAISE(ABORT,'template lineage is append-only'); END;
CREATE TABLE WorkbenchTrialDrafts (
            draft_ref TEXT NOT NULL CHECK(length(draft_ref)=48 AND draft_ref NOT GLOB '*[^0-9a-f]*') PRIMARY KEY,
            name TEXT NOT NULL DEFAULT '' CHECK(typeof(name)='text' AND length(name)<=120 AND instr(name, char(0))=0),
            base_kind TEXT NOT NULL CHECK(base_kind IN ('plan_ref', 'candidate_ref', 'trial_scenario')),
            base_ref TEXT NOT NULL CHECK(length(base_ref)=48 AND base_ref NOT GLOB '*[^0-9a-f]*'), admission_json TEXT NOT NULL,
            row_count INTEGER NOT NULL CHECK(typeof(row_count)='integer' AND row_count>0),
            revision INTEGER NOT NULL CHECK(typeof(revision)='integer' AND revision>=1),
            status TEXT NOT NULL CHECK(status IN ('editing', 'discarded')),
            validation_json TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            local_operator TEXT NOT NULL, request_key TEXT NOT NULL UNIQUE,
            FOREIGN KEY(request_key) REFERENCES WorkbenchCommandReceipts(request_key) DEFERRABLE INITIALLY DEFERRED
        );
CREATE TABLE WorkbenchTrialRows (
            row_ref TEXT NOT NULL CHECK(length(row_ref)=48 AND row_ref NOT GLOB '*[^0-9a-f]*') PRIMARY KEY, task_ref TEXT NOT NULL CHECK(length(task_ref)=48 AND task_ref NOT GLOB '*[^0-9a-f]*') UNIQUE, draft_ref TEXT NOT NULL,
            operation_ref TEXT NOT NULL, source_task_ref TEXT, source_row_ref TEXT NOT NULL,
            ordinal INTEGER NOT NULL CHECK(typeof(ordinal)='integer' AND ordinal>=0),
            original_json TEXT NOT NULL, current_json TEXT NOT NULL,
            UNIQUE(draft_ref,operation_ref), UNIQUE(draft_ref,ordinal),
            FOREIGN KEY(draft_ref) REFERENCES WorkbenchTrialDrafts(draft_ref),
            FOREIGN KEY(operation_ref) REFERENCES WorkbenchPlanSourceRefs(ref)
        );
CREATE TABLE WorkbenchTrialChanges (
            change_ref TEXT NOT NULL CHECK(length(change_ref)=48 AND change_ref NOT GLOB '*[^0-9a-f]*') PRIMARY KEY, draft_ref TEXT NOT NULL, task_ref TEXT NOT NULL,
            revision INTEGER NOT NULL, before_json TEXT NOT NULL, after_json TEXT NOT NULL,
            validation_json TEXT NOT NULL, recorded_at TEXT NOT NULL, local_operator TEXT NOT NULL,
            request_key TEXT NOT NULL UNIQUE, UNIQUE(draft_ref,revision),
            FOREIGN KEY(draft_ref) REFERENCES WorkbenchTrialDrafts(draft_ref),
            FOREIGN KEY(task_ref) REFERENCES WorkbenchTrialRows(task_ref),
            FOREIGN KEY(request_key) REFERENCES WorkbenchCommandReceipts(request_key) DEFERRABLE INITIALLY DEFERRED
        );
CREATE TABLE WorkbenchTrialScenarios (
            scenario_ref TEXT NOT NULL CHECK(length(scenario_ref)=48 AND scenario_ref NOT GLOB '*[^0-9a-f]*') PRIMARY KEY, draft_ref TEXT NOT NULL, name TEXT NOT NULL,
            revision INTEGER NOT NULL, snapshot_json TEXT NOT NULL, resources_json TEXT NOT NULL,
            saved_at TEXT NOT NULL, local_operator TEXT NOT NULL, request_key TEXT NOT NULL UNIQUE,
            FOREIGN KEY(draft_ref) REFERENCES WorkbenchTrialDrafts(draft_ref),
            FOREIGN KEY(request_key) REFERENCES WorkbenchCommandReceipts(request_key) DEFERRABLE INITIALLY DEFERRED
        );
CREATE TABLE WorkbenchTrialScenarioRows (
            row_ref TEXT NOT NULL CHECK(length(row_ref)=48 AND row_ref NOT GLOB '*[^0-9a-f]*') PRIMARY KEY, task_ref TEXT NOT NULL CHECK(length(task_ref)=48 AND task_ref NOT GLOB '*[^0-9a-f]*') UNIQUE, scenario_ref TEXT NOT NULL,
            source_row_ref TEXT NOT NULL,
            ordinal INTEGER NOT NULL CHECK(typeof(ordinal)='integer' AND ordinal>=0),
            operation_ref TEXT NOT NULL,
            current_json TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            UNIQUE(scenario_ref,source_row_ref), UNIQUE(scenario_ref,ordinal),
            FOREIGN KEY(scenario_ref) REFERENCES WorkbenchTrialScenarios(scenario_ref),
            FOREIGN KEY(source_row_ref) REFERENCES WorkbenchTrialRows(row_ref)
        );
CREATE INDEX idx_wb_trial_updated ON WorkbenchTrialDrafts(updated_at DESC,draft_ref ASC);
CREATE INDEX idx_wb_trial_status ON WorkbenchTrialDrafts(status,updated_at DESC,draft_ref ASC);
CREATE INDEX idx_wb_trial_base ON WorkbenchTrialDrafts(base_kind,base_ref,updated_at DESC,draft_ref ASC);
CREATE INDEX idx_wb_trial_scenario_saved ON WorkbenchTrialScenarios(saved_at DESC,scenario_ref ASC);
CREATE INDEX idx_wb_trial_scenario_draft ON WorkbenchTrialScenarios(draft_ref,saved_at DESC);
CREATE TRIGGER wb_trialdrafts_no_delete BEFORE DELETE ON WorkbenchTrialDrafts BEGIN SELECT RAISE(ABORT,'trial evidence is permanent'); END;
CREATE TRIGGER wb_trialrows_no_delete BEFORE DELETE ON WorkbenchTrialRows BEGIN SELECT RAISE(ABORT,'trial evidence is permanent'); END;
CREATE TRIGGER wb_trialchanges_no_update BEFORE UPDATE ON WorkbenchTrialChanges BEGIN SELECT RAISE(ABORT,'trial evidence is permanent'); END;
CREATE TRIGGER wb_trialchanges_no_delete BEFORE DELETE ON WorkbenchTrialChanges BEGIN SELECT RAISE(ABORT,'trial evidence is permanent'); END;
CREATE TRIGGER wb_trialscenarios_no_update BEFORE UPDATE ON WorkbenchTrialScenarios BEGIN SELECT RAISE(ABORT,'trial evidence is permanent'); END;
CREATE TRIGGER wb_trialscenarios_no_delete BEFORE DELETE ON WorkbenchTrialScenarios BEGIN SELECT RAISE(ABORT,'trial evidence is permanent'); END;
CREATE TRIGGER wb_trialscenariorows_no_update BEFORE UPDATE ON WorkbenchTrialScenarioRows BEGIN SELECT RAISE(ABORT,'trial evidence is permanent'); END;
CREATE TRIGGER wb_trialscenariorows_no_delete BEFORE DELETE ON WorkbenchTrialScenarioRows BEGIN SELECT RAISE(ABORT,'trial evidence is permanent'); END;
CREATE TRIGGER wb_trialdrafts_identity BEFORE UPDATE OF draft_ref, name, base_kind, base_ref, admission_json, row_count, created_at, local_operator, request_key ON WorkbenchTrialDrafts WHEN NEW.draft_ref IS NOT OLD.draft_ref OR NEW.name IS NOT OLD.name OR NEW.base_kind IS NOT OLD.base_kind OR NEW.base_ref IS NOT OLD.base_ref OR NEW.admission_json IS NOT OLD.admission_json OR NEW.row_count IS NOT OLD.row_count OR NEW.created_at IS NOT OLD.created_at OR NEW.local_operator IS NOT OLD.local_operator OR NEW.request_key IS NOT OLD.request_key BEGIN SELECT RAISE(ABORT,'trial baseline is immutable'); END;
CREATE TRIGGER wb_trialrows_identity BEFORE UPDATE OF row_ref, task_ref, draft_ref, operation_ref, source_task_ref, source_row_ref, ordinal, original_json ON WorkbenchTrialRows WHEN NEW.row_ref IS NOT OLD.row_ref OR NEW.task_ref IS NOT OLD.task_ref OR NEW.draft_ref IS NOT OLD.draft_ref OR NEW.operation_ref IS NOT OLD.operation_ref OR NEW.source_task_ref IS NOT OLD.source_task_ref OR NEW.source_row_ref IS NOT OLD.source_row_ref OR NEW.ordinal IS NOT OLD.ordinal OR NEW.original_json IS NOT OLD.original_json BEGIN SELECT RAISE(ABORT,'trial baseline is immutable'); END;
CREATE TRIGGER wb_trial_transition BEFORE UPDATE ON WorkbenchTrialDrafts
        WHEN OLD.status<>'editing' OR NEW.revision<>OLD.revision+1
        BEGIN SELECT RAISE(ABORT,'invalid trial transition'); END;
CREATE TRIGGER wb_trial_closed_rows BEFORE UPDATE ON WorkbenchTrialRows
        WHEN (SELECT status FROM WorkbenchTrialDrafts WHERE draft_ref=OLD.draft_ref)<>'editing'
        BEGIN SELECT RAISE(ABORT,'closed trial is immutable'); END;
CREATE TABLE WorkbenchHistoryEntries (
            entry_ref TEXT NOT NULL PRIMARY KEY,
            timeline TEXT NOT NULL,
            source_kind TEXT NOT NULL,
            state TEXT NOT NULL,
            occurred_at TEXT,
            occurred_day TEXT,
            occurred_us INTEGER CHECK(occurred_us IS NULL OR (typeof(occurred_us) = 'integer' AND occurred_us BETWEEN -62135596800000000 AND 253402300799999999)),
            time_basis TEXT,
            static_label TEXT,
            run_ref TEXT,
            candidate_ref TEXT,
            scenario_ref TEXT,
            draft_ref TEXT,
            plan_ref TEXT,
            plan_version INTEGER,
            receipt_ref TEXT,
            request_key TEXT NOT NULL UNIQUE,
            baseline_plan_ref TEXT,
            baseline_version INTEGER,
            selected_candidate_ref TEXT,
            selection_json TEXT NOT NULL,
            times_json TEXT NOT NULL,
            objective_json TEXT NOT NULL,
            static_condition_digest TEXT CHECK(static_condition_digest IS NULL OR (typeof(static_condition_digest) = 'text' AND length(static_condition_digest) = 32 AND static_condition_digest NOT GLOB '*[^0-9a-f]*')),
            default_7d_calendar_digest TEXT CHECK(default_7d_calendar_digest IS NULL OR (typeof(default_7d_calendar_digest) = 'text' AND length(default_7d_calendar_digest) = 32 AND default_7d_calendar_digest NOT GLOB '*[^0-9a-f]*')),
            CHECK(
                (timeline = 'run' AND source_kind = 'run'
                 AND run_ref IS NOT NULL AND length(run_ref) = 48 AND run_ref NOT GLOB '*[^0-9a-f]*'
                 AND entry_ref = 'run:' || run_ref
                 AND ((state IN ('queued', 'running') AND receipt_ref IS NULL)
                   OR (state IN ('complete', 'partial', 'failed', 'interrupted')
                       AND receipt_ref IS NOT NULL AND length(receipt_ref) = 48
                       AND receipt_ref NOT GLOB '*[^0-9a-f]*')))
                OR
                (timeline = 'official' AND source_kind IN ('candidate_adoption', 'trial_adoption') AND state = 'committed'
                 AND plan_version IS NOT NULL AND plan_ref IS NOT NULL
                 AND receipt_ref IS NOT NULL AND length(receipt_ref) = 32
                 AND receipt_ref NOT GLOB '*[^0-9a-f]*'
                 AND entry_ref = 'adoption:' || receipt_ref)
            ),
            FOREIGN KEY (plan_version) REFERENCES ScheduleHistory(version)
        );
CREATE INDEX idx_wb_history_timeline_order ON WorkbenchHistoryEntries(timeline, state, occurred_day, occurred_us, entry_ref);
CREATE INDEX idx_wb_history_candidate_adoption ON WorkbenchHistoryEntries(candidate_ref) WHERE timeline = 'official' AND source_kind = 'candidate_adoption';
CREATE INDEX idx_wb_history_scenario_adoption ON WorkbenchHistoryEntries(scenario_ref) WHERE timeline = 'official' AND source_kind = 'trial_adoption';
CREATE TABLE WorkbenchCalibrationAdoptions (
            adoption_ref TEXT NOT NULL CHECK(length(adoption_ref)=48 AND adoption_ref NOT GLOB '*[^0-9a-f]*') PRIMARY KEY,
            template_operation_ref TEXT NOT NULL REFERENCES WorkbenchEntityRefs(ref),
            request_key TEXT NOT NULL UNIQUE,
            template_revision_before INTEGER NOT NULL CHECK(typeof(template_revision_before)='integer' AND template_revision_before>0),
            template_revision_after INTEGER NOT NULL CHECK(typeof(template_revision_after)='integer' AND template_revision_after>=template_revision_before),
            old_unit_us INTEGER CHECK(old_unit_us IS NULL OR (typeof(old_unit_us) = 'integer' AND old_unit_us BETWEEN 0 AND 900000000000000)),
            new_unit_us INTEGER NOT NULL CHECK(typeof(new_unit_us) = 'integer' AND new_unit_us BETWEEN 0 AND 900000000000000),
            reason TEXT NOT NULL CHECK(length(trim(reason)) BETWEEN 1 AND 2000),
            declared_operator TEXT NOT NULL CHECK(length(trim(declared_operator)) BETWEEN 1 AND 100),
            application_operator TEXT NOT NULL CHECK(length(trim(application_operator)) BETWEEN 1 AND 512),
            adopted_at TEXT NOT NULL, generated_at TEXT NOT NULL,
            method_version TEXT NOT NULL,
            sample_count INTEGER NOT NULL CHECK(typeof(sample_count)='integer' AND sample_count BETWEEN 5 AND 20),
            evidence_json TEXT NOT NULL, template_before TEXT NOT NULL, template_after TEXT NOT NULL,
            FOREIGN KEY(request_key) REFERENCES WorkbenchCommandReceipts(request_key) DEFERRABLE INITIALLY DEFERRED
        );
CREATE INDEX idx_wb_calibration_adoption_template ON WorkbenchCalibrationAdoptions(template_operation_ref);
CREATE TRIGGER wb_calibration_adoption_no_update BEFORE UPDATE ON WorkbenchCalibrationAdoptions BEGIN SELECT RAISE(ABORT,'calibration adoption is immutable'); END;
CREATE TRIGGER wb_calibration_adoption_no_delete BEFORE DELETE ON WorkbenchCalibrationAdoptions BEGIN SELECT RAISE(ABORT,'calibration adoption is immutable'); END;
CREATE TABLE WorkbenchOutsourcingReceipts (
            outsourcing_ref TEXT NOT NULL CHECK(length(outsourcing_ref)=48 AND outsourcing_ref NOT GLOB '*[^0-9a-f]*') PRIMARY KEY,
            target_kind TEXT NOT NULL CHECK(target_kind IN ('single', 'merged')),
            batch_ref TEXT NOT NULL, supplier_ref TEXT NOT NULL,
            origin_json TEXT NOT NULL, identity_json TEXT NOT NULL, created_at TEXT NOT NULL,
            latest_fact_ref TEXT NOT NULL CHECK(length(latest_fact_ref)=48 AND latest_fact_ref NOT GLOB '*[^0-9a-f]*'),
            history_count INTEGER NOT NULL CHECK(typeof(history_count)='integer' AND history_count>0),
            sent TEXT NOT NULL, planned TEXT NOT NULL, returned TEXT,
            confirmed_state TEXT NOT NULL CHECK(confirmed_state IN ('in_transit', 'partially_returned', 'returned', 'awaiting_confirmation')),
            declared_operator TEXT NOT NULL CHECK(typeof(declared_operator) = 'text' AND instr(declared_operator, char(0)) = 0 AND length(trim(declared_operator, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288))) > 0),
            local_operator TEXT NOT NULL CHECK(typeof(local_operator) = 'text' AND instr(local_operator, char(0)) = 0 AND length(trim(local_operator, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288))) > 0),
            reason TEXT NOT NULL CHECK(typeof(reason) = 'text' AND instr(reason, char(0)) = 0 AND length(trim(reason, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288))) > 0),
            recorded_at TEXT NOT NULL,
            returned_quantity INTEGER NOT NULL DEFAULT 0 CHECK(typeof(returned_quantity)='integer'
                AND returned_quantity>=0 AND (confirmed_state IN ('partially_returned', 'returned') OR returned_quantity=0)),
            last_arrival_at TEXT,
            CHECK(planned>=sent AND (returned IS NULL OR returned>=sent)),
            CHECK(sent<=recorded_at AND (returned IS NULL OR returned<=recorded_at)),
            CHECK((confirmed_state='returned')=(returned IS NOT NULL)),
            FOREIGN KEY(batch_ref) REFERENCES WorkbenchEntityRefs(ref),
            FOREIGN KEY(supplier_ref) REFERENCES WorkbenchEntityRefs(ref)
        );
CREATE TABLE WorkbenchOutsourcingMembers (
            operation_ref TEXT PRIMARY KEY NOT NULL, outsourcing_ref TEXT NOT NULL,
            FOREIGN KEY(operation_ref) REFERENCES WorkbenchPlanSourceRefs(ref),
            FOREIGN KEY(outsourcing_ref) REFERENCES WorkbenchOutsourcingReceipts(outsourcing_ref));
CREATE INDEX idx_wb_outsourcing_members_receipt ON WorkbenchOutsourcingMembers(outsourcing_ref);
CREATE INDEX idx_wb_outsourcing_receipts_batch ON WorkbenchOutsourcingReceipts(batch_ref, outsourcing_ref);
CREATE INDEX idx_wb_outsourcing_receipts_awaiting ON WorkbenchOutsourcingReceipts(outsourcing_ref, planned) WHERE confirmed_state != 'returned';
CREATE INDEX idx_wb_outsourcing_receipts_returned ON WorkbenchOutsourcingReceipts(outsourcing_ref) WHERE confirmed_state = 'returned';
CREATE INDEX idx_wb_outsourcing_external_ops ON BatchOperations(batch_id COLLATE NOCASE, piece_id COLLATE NOCASE, seq, id) WHERE source='external';
CREATE TABLE WorkbenchOutsourcingFacts (
            fact_ref TEXT NOT NULL CHECK(length(fact_ref)=48 AND fact_ref NOT GLOB '*[^0-9a-f]*') PRIMARY KEY, outsourcing_ref TEXT NOT NULL,
            sequence INTEGER NOT NULL CHECK(typeof(sequence)='integer' AND sequence>0), previous_fact_ref TEXT,
            sent TEXT NOT NULL, planned TEXT NOT NULL, returned TEXT,
            confirmed_state TEXT NOT NULL CHECK(confirmed_state IN ('in_transit', 'partially_returned', 'returned', 'awaiting_confirmation')),
            declared_operator TEXT NOT NULL CHECK(typeof(declared_operator) = 'text' AND instr(declared_operator, char(0)) = 0 AND length(trim(declared_operator, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288))) > 0),
            local_operator TEXT NOT NULL CHECK(typeof(local_operator) = 'text' AND instr(local_operator, char(0)) = 0 AND length(trim(local_operator, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288))) > 0),
            reason TEXT NOT NULL CHECK(typeof(reason) = 'text' AND instr(reason, char(0)) = 0 AND length(trim(reason, char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288))) > 0), recorded_at TEXT NOT NULL,
            before_json TEXT NOT NULL, request_key TEXT NOT NULL UNIQUE,
            arrival_at TEXT,
            arrival_quantity INTEGER NOT NULL DEFAULT 0 CHECK(typeof(arrival_quantity)='integer' AND arrival_quantity>=0),
            UNIQUE(outsourcing_ref,sequence), UNIQUE(previous_fact_ref),
            CHECK(planned>=sent AND (returned IS NULL OR returned>=sent)),
            CHECK(sent<=recorded_at AND (returned IS NULL OR returned<=recorded_at)),
            CHECK((confirmed_state='returned')=(returned IS NOT NULL)),
            FOREIGN KEY(outsourcing_ref) REFERENCES WorkbenchOutsourcingReceipts(outsourcing_ref),
            FOREIGN KEY(previous_fact_ref) REFERENCES WorkbenchOutsourcingFacts(fact_ref),
            FOREIGN KEY(request_key) REFERENCES WorkbenchCommandReceipts(request_key) DEFERRABLE INITIALLY DEFERRED);
CREATE TRIGGER wb_outsourcing_fact_sequence BEFORE INSERT ON WorkbenchOutsourcingFacts BEGIN
            SELECT CASE WHEN NEW.sequence<>COALESCE((SELECT MAX(sequence) FROM WorkbenchOutsourcingFacts
                WHERE outsourcing_ref=NEW.outsourcing_ref),0)+1 OR NEW.previous_fact_ref IS NOT
                (SELECT fact_ref FROM WorkbenchOutsourcingFacts WHERE outsourcing_ref=NEW.outsourcing_ref ORDER BY sequence DESC LIMIT 1)
                THEN RAISE(ABORT,'outsourcing fact sequence mismatch') END;
            SELECT CASE WHEN (SELECT COUNT(*) FROM WorkbenchOutsourcingMembers WHERE outsourcing_ref=NEW.outsourcing_ref)<
                (SELECT CASE target_kind WHEN 'single' THEN 1 ELSE 2 END FROM WorkbenchOutsourcingReceipts WHERE outsourcing_ref=NEW.outsourcing_ref)
                THEN RAISE(ABORT,'outsourcing members incomplete') END; END;
CREATE TRIGGER wb_outsourcing_members_sealed BEFORE INSERT ON WorkbenchOutsourcingMembers
            WHEN EXISTS(SELECT 1 FROM WorkbenchOutsourcingFacts WHERE outsourcing_ref=NEW.outsourcing_ref)
              OR EXISTS(SELECT 1 FROM WorkbenchOutsourcingReceipts r JOIN WorkbenchOutsourcingMembers m
                  ON m.outsourcing_ref=r.outsourcing_ref WHERE r.outsourcing_ref=NEW.outsourcing_ref AND r.target_kind='single')
            BEGIN SELECT RAISE(ABORT,'outsourcing membership is sealed'); END;
CREATE TRIGGER wb_outsourcing_receipts_identity_immutable
            BEFORE UPDATE ON WorkbenchOutsourcingReceipts
            WHEN NEW.outsourcing_ref IS NOT OLD.outsourcing_ref
              OR NEW.target_kind IS NOT OLD.target_kind
              OR NEW.batch_ref IS NOT OLD.batch_ref
              OR NEW.supplier_ref IS NOT OLD.supplier_ref
              OR NEW.origin_json IS NOT OLD.origin_json
              OR NEW.identity_json IS NOT OLD.identity_json
              OR NEW.created_at IS NOT OLD.created_at
              OR NEW.history_count IS NOT OLD.history_count + 1
            BEGIN SELECT RAISE(ABORT,'outsourcing receipt identity is immutable'); END;
CREATE TRIGGER wb_outsourcing_receipts_no_delete BEFORE DELETE ON WorkbenchOutsourcingReceipts BEGIN SELECT RAISE(ABORT,'outsourcing evidence is permanent'); END;
CREATE TRIGGER wb_outsourcing_members_no_update BEFORE UPDATE ON WorkbenchOutsourcingMembers BEGIN SELECT RAISE(ABORT,'outsourcing evidence is permanent'); END;
CREATE TRIGGER wb_outsourcing_members_no_delete BEFORE DELETE ON WorkbenchOutsourcingMembers BEGIN SELECT RAISE(ABORT,'outsourcing evidence is permanent'); END;
CREATE TRIGGER wb_outsourcing_facts_no_update BEFORE UPDATE ON WorkbenchOutsourcingFacts BEGIN SELECT RAISE(ABORT,'outsourcing evidence is permanent'); END;
CREATE TRIGGER wb_outsourcing_facts_no_delete BEFORE DELETE ON WorkbenchOutsourcingFacts BEGIN SELECT RAISE(ABORT,'outsourcing evidence is permanent'); END;
CREATE TABLE WorkbenchDashboardItems (
            item_ref TEXT NOT NULL CHECK(length(item_ref)=48 AND item_ref NOT GLOB '*[^0-9a-f]*') PRIMARY KEY,
            category TEXT NOT NULL CHECK(category IN ('delivery', 'actual', 'external', 'downtime', 'material')),
            batch_ref TEXT,
            task_ref TEXT CHECK(task_ref IS NULL OR (length(task_ref)=48 AND task_ref NOT GLOB '*[^0-9a-f]*')),
            outsourcing_ref TEXT,
            CHECK((category IN ('delivery', 'material') AND batch_ref IS NOT NULL AND task_ref IS NULL AND outsourcing_ref IS NULL)
               OR (category IN ('actual', 'downtime') AND task_ref IS NOT NULL AND batch_ref IS NULL AND outsourcing_ref IS NULL)
               OR (category='external' AND outsourcing_ref IS NOT NULL AND batch_ref IS NULL AND task_ref IS NULL)),
            UNIQUE(category,batch_ref), UNIQUE(category,task_ref), UNIQUE(outsourcing_ref),
            FOREIGN KEY(batch_ref) REFERENCES WorkbenchEntityRefs(ref),
            FOREIGN KEY(outsourcing_ref) REFERENCES WorkbenchOutsourcingReceipts(outsourcing_ref)
        );
CREATE TABLE WorkbenchDashboardStates (
            item_ref TEXT PRIMARY KEY NOT NULL, revision INTEGER NOT NULL CHECK(typeof(revision)='integer' AND revision>0),
            handling_json TEXT NOT NULL, origin_json TEXT NOT NULL, updated_at TEXT NOT NULL,
            FOREIGN KEY(item_ref) REFERENCES WorkbenchDashboardItems(item_ref)
        );
CREATE TABLE WorkbenchDashboardHistory (
            history_ref TEXT NOT NULL CHECK(length(history_ref)=48 AND history_ref NOT GLOB '*[^0-9a-f]*') PRIMARY KEY, item_ref TEXT NOT NULL,
            sequence INTEGER NOT NULL CHECK(typeof(sequence)='integer' AND sequence>0),
            action TEXT NOT NULL CHECK(action IN ('transition', 'reopen')), before_json TEXT NOT NULL, after_json TEXT NOT NULL,
            source_json TEXT NOT NULL,
            reason TEXT, local_operator TEXT NOT NULL, recorded_at TEXT NOT NULL, request_key TEXT NOT NULL UNIQUE,
            UNIQUE(item_ref,sequence), FOREIGN KEY(item_ref) REFERENCES WorkbenchDashboardStates(item_ref),
            FOREIGN KEY(request_key) REFERENCES WorkbenchCommandReceipts(request_key) DEFERRABLE INITIALLY DEFERRED
        );
CREATE TABLE WorkbenchDashboardDowntimeRefs (
            ref TEXT NOT NULL CHECK(length(ref)=48 AND ref NOT GLOB '*[^0-9a-f]*') PRIMARY KEY, source_id INTEGER NOT NULL, active INTEGER NOT NULL CHECK(active IN (0, 1)),
            revision INTEGER NOT NULL CHECK(typeof(revision)='integer' AND revision>0)
        );
CREATE UNIQUE INDEX idx_wb_dashboard_downtime_active ON WorkbenchDashboardDowntimeRefs(source_id) WHERE active=1;
CREATE TRIGGER wb_dashboard_batch_insert AFTER INSERT ON WorkbenchEntityRefs
            WHEN NEW.kind='batch' AND NEW.active=1 BEGIN
            INSERT INTO WorkbenchDashboardItems(item_ref,category,batch_ref) VALUES(lower(hex(randomblob(24))),'delivery',NEW.ref);
            INSERT INTO WorkbenchDashboardItems(item_ref,category,batch_ref) VALUES(lower(hex(randomblob(24))),'material',NEW.ref); END;
CREATE TRIGGER wb_dashboard_task_insert AFTER INSERT ON Schedule BEGIN
            INSERT INTO WorkbenchDashboardItems(item_ref,category,task_ref) VALUES(lower(hex(randomblob(24))),'actual',NEW.task_ref);
            INSERT INTO WorkbenchDashboardItems(item_ref,category,task_ref) VALUES(lower(hex(randomblob(24))),'downtime',NEW.task_ref); END;
CREATE TRIGGER wb_dashboard_external_receipt_insert AFTER INSERT ON WorkbenchOutsourcingReceipts BEGIN
            INSERT INTO WorkbenchDashboardItems(item_ref,category,outsourcing_ref) VALUES(lower(hex(randomblob(24))),'external',NEW.outsourcing_ref); END;
CREATE TRIGGER wb_dashboard_downtime_insert AFTER INSERT ON MachineDowntimes BEGIN
            INSERT INTO WorkbenchDashboardDowntimeRefs(ref,source_id,active,revision)
            VALUES(lower(hex(randomblob(24))),NEW.id,1,1); END;
CREATE TRIGGER wb_dashboard_downtime_update AFTER UPDATE ON MachineDowntimes BEGIN
            UPDATE WorkbenchDashboardDowntimeRefs SET source_id=NEW.id,revision=revision+1 WHERE source_id=OLD.id AND active=1; END;
CREATE TRIGGER wb_dashboard_downtime_delete AFTER DELETE ON MachineDowntimes BEGIN
            UPDATE WorkbenchDashboardDowntimeRefs SET active=0,revision=revision+1 WHERE source_id=OLD.id AND active=1; END;
CREATE TRIGGER wb_dashboard_state_identity BEFORE UPDATE ON WorkbenchDashboardStates
            WHEN NEW.item_ref IS NOT OLD.item_ref OR NEW.origin_json IS NOT OLD.origin_json OR NEW.revision<>OLD.revision+1
            BEGIN SELECT RAISE(ABORT,'dashboard origin is permanent'); END;
CREATE TRIGGER wb_dashboard_items_no_update BEFORE UPDATE ON WorkbenchDashboardItems BEGIN SELECT RAISE(ABORT,'dashboard evidence is permanent'); END;
CREATE TRIGGER wb_dashboard_items_no_delete BEFORE DELETE ON WorkbenchDashboardItems BEGIN SELECT RAISE(ABORT,'dashboard evidence is permanent'); END;
CREATE TRIGGER wb_dashboard_history_no_update BEFORE UPDATE ON WorkbenchDashboardHistory BEGIN SELECT RAISE(ABORT,'dashboard evidence is permanent'); END;
CREATE TRIGGER wb_dashboard_history_no_delete BEFORE DELETE ON WorkbenchDashboardHistory BEGIN SELECT RAISE(ABORT,'dashboard evidence is permanent'); END;
CREATE TRIGGER wb_dashboard_states_no_delete BEFORE DELETE ON WorkbenchDashboardStates BEGIN SELECT RAISE(ABORT,'dashboard evidence is permanent'); END;
CREATE TRIGGER wb_dashboard_downtimerefs_no_delete BEFORE DELETE ON WorkbenchDashboardDowntimeRefs BEGIN SELECT RAISE(ABORT,'dashboard evidence is permanent'); END;
CREATE TABLE BatchExternalContexts (
            operation_id INTEGER PRIMARY KEY,
            part_no TEXT NOT NULL, sequence INTEGER NOT NULL CHECK(typeof(sequence) = 'integer' AND sequence BETWEEN 1 AND 9007199254740991),
            template_operation_id INTEGER, template_status TEXT,
            group_id TEXT,
            start_sequence INTEGER CHECK(start_sequence IS NULL OR (typeof(start_sequence) = 'integer' AND start_sequence BETWEEN 1 AND 9007199254740991)),
            end_sequence INTEGER CHECK(end_sequence IS NULL OR (typeof(end_sequence) = 'integer' AND end_sequence BETWEEN 1 AND 9007199254740991)),
            merge_mode TEXT CHECK(merge_mode IS NULL OR merge_mode IN ('separate', 'merged')),
            total_us INTEGER CHECK(total_us IS NULL OR (typeof(total_us) = 'integer' AND total_us BETWEEN 1 AND 3153600000000000)), supplier_id TEXT, group_ref TEXT,
            template_operation_ref TEXT,
            origin TEXT NOT NULL CHECK(origin IN ('template_copy', 'instance_copy')),
            captured_at TEXT NOT NULL,
            CHECK ((start_sequence IS NULL) = (end_sequence IS NULL) AND (start_sequence IS NULL OR start_sequence <= end_sequence)),
            FOREIGN KEY(operation_id) REFERENCES BatchOperations(id) ON DELETE CASCADE);
CREATE TABLE WorkbenchCalendarDefaults (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            state_ref TEXT NOT NULL DEFAULT (lower(hex(randomblob(24)))),
            revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0), periods_json TEXT NOT NULL);
CREATE TABLE MachineOpTypes (
            machine_id TEXT NOT NULL REFERENCES Machines(machine_id) ON DELETE CASCADE,
            op_type_id TEXT NOT NULL REFERENCES OpTypes(op_type_id),
            PRIMARY KEY(machine_id, op_type_id));
CREATE INDEX idx_machine_op_types_type ON MachineOpTypes(op_type_id);
CREATE TRIGGER wb_machine_types_insert AFTER INSERT ON MachineOpTypes BEGIN
            UPDATE WorkbenchEntityRefs SET revision=revision+1 WHERE active=1 AND ((kind='machine' AND entity_key=NEW.machine_id) OR (kind='op_type' AND entity_key=NEW.op_type_id));
        END;
CREATE TRIGGER wb_machine_types_update AFTER UPDATE ON MachineOpTypes BEGIN
            UPDATE WorkbenchEntityRefs SET revision=revision+1 WHERE active=1 AND ((kind='machine' AND entity_key=OLD.machine_id) OR (kind='machine' AND entity_key=NEW.machine_id) OR (kind='op_type' AND entity_key=OLD.op_type_id) OR (kind='op_type' AND entity_key=NEW.op_type_id));
        END;
CREATE TRIGGER wb_machine_types_delete AFTER DELETE ON MachineOpTypes BEGIN
            UPDATE WorkbenchEntityRefs SET revision=revision+1 WHERE active=1 AND ((kind='machine' AND entity_key=OLD.machine_id) OR (kind='op_type' AND entity_key=OLD.op_type_id));
        END;
CREATE TABLE BatchMaterialStages (
            requirement_id INTEGER PRIMARY KEY REFERENCES BatchMaterials(id) ON DELETE CASCADE,
            operation_id INTEGER NOT NULL REFERENCES BatchOperations(id) ON DELETE RESTRICT);
CREATE TABLE BatchMaterialArrivals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            requirement_id INTEGER NOT NULL REFERENCES BatchMaterials(id) ON DELETE CASCADE,
            arrival_date TEXT NOT NULL,
            quantity REAL NOT NULL CHECK(typeof(quantity) IN ('integer', 'real') AND quantity > 0 AND quantity <= 9007199254740991));
CREATE INDEX idx_material_arrival_requirement ON BatchMaterialArrivals(requirement_id);
CREATE TABLE BatchQuantitySplits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_batch_id TEXT NOT NULL REFERENCES Batches(batch_id),
            child_batch_id TEXT NOT NULL UNIQUE REFERENCES Batches(batch_id),
            original_quantity INTEGER NOT NULL,
            split_quantity INTEGER NOT NULL,
            allocation_date TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE INDEX idx_batch_quantity_splits_source ON BatchQuantitySplits(source_batch_id);
CREATE TABLE WorkbenchSourceRevisions (
        source_key TEXT PRIMARY KEY NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1 CHECK(typeof(revision) = 'integer' AND revision >= 1)
    );
CREATE TRIGGER wb_src_rev_parts_insert AFTER INSERT ON "Parts" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'parts'; END;
CREATE TRIGGER wb_src_rev_parts_update AFTER UPDATE ON "Parts" WHEN OLD."part_no" IS NOT NEW."part_no" OR OLD."part_name" IS NOT NEW."part_name" OR OLD."route_raw" IS NOT NEW."route_raw" OR OLD."route_parsed" IS NOT NEW."route_parsed" OR OLD."remark" IS NOT NEW."remark" OR OLD."route_confirmed_at" IS NOT NEW."route_confirmed_at" OR OLD."source_confirmed_at" IS NOT NEW."source_confirmed_at" OR OLD."hours_confirmed_at" IS NOT NEW."hours_confirmed_at" OR OLD."created_at" IS NOT NEW."created_at" OR OLD."updated_at" IS NOT NEW."updated_at" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'parts'; END;
CREATE TRIGGER wb_src_rev_parts_delete AFTER DELETE ON "Parts" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'parts'; END;
CREATE TRIGGER wb_src_rev_partoperations_insert AFTER INSERT ON "PartOperations" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'part_operations'; END;
CREATE TRIGGER wb_src_rev_partoperations_update AFTER UPDATE ON "PartOperations" WHEN OLD."id" IS NOT NEW."id" OR OLD."part_no" IS NOT NEW."part_no" OR OLD."seq" IS NOT NEW."seq" OR OLD."op_type_id" IS NOT NEW."op_type_id" OR OLD."op_type_name" IS NOT NEW."op_type_name" OR OLD."source" IS NOT NEW."source" OR OLD."supplier_id" IS NOT NEW."supplier_id" OR OLD."ext_us" IS NOT NEW."ext_us" OR OLD."ext_group_id" IS NOT NEW."ext_group_id" OR OLD."setup_us" IS NOT NEW."setup_us" OR OLD."unit_us" IS NOT NEW."unit_us" OR OLD."status" IS NOT NEW."status" OR OLD."source_confirmed_at" IS NOT NEW."source_confirmed_at" OR OLD."hours_confirmed_at" IS NOT NEW."hours_confirmed_at" OR OLD."created_at" IS NOT NEW."created_at" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'part_operations'; END;
CREATE TRIGGER wb_src_rev_partoperations_delete AFTER DELETE ON "PartOperations" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'part_operations'; END;
CREATE TRIGGER wb_src_rev_externalgroups_insert AFTER INSERT ON "ExternalGroups" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'external_groups'; END;
CREATE TRIGGER wb_src_rev_externalgroups_update AFTER UPDATE ON "ExternalGroups" WHEN OLD."group_id" IS NOT NEW."group_id" OR OLD."part_no" IS NOT NEW."part_no" OR OLD."start_seq" IS NOT NEW."start_seq" OR OLD."end_seq" IS NOT NEW."end_seq" OR OLD."merge_mode" IS NOT NEW."merge_mode" OR OLD."total_us" IS NOT NEW."total_us" OR OLD."supplier_id" IS NOT NEW."supplier_id" OR OLD."remark" IS NOT NEW."remark" OR OLD."created_at" IS NOT NEW."created_at" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'external_groups'; END;
CREATE TRIGGER wb_src_rev_externalgroups_delete AFTER DELETE ON "ExternalGroups" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'external_groups'; END;
CREATE TRIGGER wb_src_rev_optypes_insert AFTER INSERT ON "OpTypes" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'op_types'; END;
CREATE TRIGGER wb_src_rev_optypes_update AFTER UPDATE ON "OpTypes" WHEN OLD."op_type_id" IS NOT NEW."op_type_id" OR OLD."name" IS NOT NEW."name" OR OLD."category" IS NOT NEW."category" OR OLD."remark" IS NOT NEW."remark" OR OLD."created_at" IS NOT NEW."created_at" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'op_types'; END;
CREATE TRIGGER wb_src_rev_optypes_delete AFTER DELETE ON "OpTypes" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'op_types'; END;
CREATE TRIGGER wb_src_rev_machines_insert AFTER INSERT ON "Machines" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'machines'; END;
CREATE TRIGGER wb_src_rev_machines_update AFTER UPDATE ON "Machines" WHEN OLD."machine_id" IS NOT NEW."machine_id" OR OLD."name" IS NOT NEW."name" OR OLD."category" IS NOT NEW."category" OR OLD."status" IS NOT NEW."status" OR OLD."remark" IS NOT NEW."remark" OR OLD."created_at" IS NOT NEW."created_at" OR OLD."updated_at" IS NOT NEW."updated_at" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'machines'; END;
CREATE TRIGGER wb_src_rev_machines_delete AFTER DELETE ON "Machines" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'machines'; END;
CREATE TRIGGER wb_src_rev_machineoptypes_insert AFTER INSERT ON "MachineOpTypes" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'machine_op_types'; END;
CREATE TRIGGER wb_src_rev_machineoptypes_update AFTER UPDATE ON "MachineOpTypes" WHEN OLD."machine_id" IS NOT NEW."machine_id" OR OLD."op_type_id" IS NOT NEW."op_type_id" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'machine_op_types'; END;
CREATE TRIGGER wb_src_rev_machineoptypes_delete AFTER DELETE ON "MachineOpTypes" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'machine_op_types'; END;
CREATE TRIGGER wb_src_rev_machinedowntimes_insert AFTER INSERT ON "MachineDowntimes" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'machine_downtimes'; END;
CREATE TRIGGER wb_src_rev_machinedowntimes_update AFTER UPDATE ON "MachineDowntimes" WHEN OLD."id" IS NOT NEW."id" OR OLD."machine_id" IS NOT NEW."machine_id" OR OLD."scope_type" IS NOT NEW."scope_type" OR OLD."scope_value" IS NOT NEW."scope_value" OR OLD."start_time" IS NOT NEW."start_time" OR OLD."end_time" IS NOT NEW."end_time" OR OLD."start_us" IS NOT NEW."start_us" OR OLD."end_us" IS NOT NEW."end_us" OR OLD."reason_code" IS NOT NEW."reason_code" OR OLD."reason_detail" IS NOT NEW."reason_detail" OR OLD."status" IS NOT NEW."status" OR OLD."created_at" IS NOT NEW."created_at" OR OLD."updated_at" IS NOT NEW."updated_at" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'machine_downtimes'; END;
CREATE TRIGGER wb_src_rev_machinedowntimes_delete AFTER DELETE ON "MachineDowntimes" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'machine_downtimes'; END;
CREATE TRIGGER wb_src_rev_operators_insert AFTER INSERT ON "Operators" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'operators'; END;
CREATE TRIGGER wb_src_rev_operators_update AFTER UPDATE ON "Operators" WHEN OLD."operator_id" IS NOT NEW."operator_id" OR OLD."name" IS NOT NEW."name" OR OLD."status" IS NOT NEW."status" OR OLD."max_concurrent_machines" IS NOT NEW."max_concurrent_machines" OR OLD."remark" IS NOT NEW."remark" OR OLD."created_at" IS NOT NEW."created_at" OR OLD."updated_at" IS NOT NEW."updated_at" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'operators'; END;
CREATE TRIGGER wb_src_rev_operators_delete AFTER DELETE ON "Operators" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'operators'; END;
CREATE TRIGGER wb_src_rev_operatorskill_insert AFTER INSERT ON "OperatorSkill" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'operator_skills'; END;
CREATE TRIGGER wb_src_rev_operatorskill_update AFTER UPDATE ON "OperatorSkill" WHEN OLD."id" IS NOT NEW."id" OR OLD."operator_id" IS NOT NEW."operator_id" OR OLD."op_type_id" IS NOT NEW."op_type_id" OR OLD."skill_level" IS NOT NEW."skill_level" OR OLD."is_primary" IS NOT NEW."is_primary" OR OLD."created_at" IS NOT NEW."created_at" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'operator_skills'; END;
CREATE TRIGGER wb_src_rev_operatorskill_delete AFTER DELETE ON "OperatorSkill" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'operator_skills'; END;
CREATE TRIGGER wb_src_rev_operatormachine_insert AFTER INSERT ON "OperatorMachine" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'operator_machines'; END;
CREATE TRIGGER wb_src_rev_operatormachine_update AFTER UPDATE ON "OperatorMachine" WHEN OLD."id" IS NOT NEW."id" OR OLD."operator_id" IS NOT NEW."operator_id" OR OLD."machine_id" IS NOT NEW."machine_id" OR OLD."skill_level" IS NOT NEW."skill_level" OR OLD."is_primary" IS NOT NEW."is_primary" OR OLD."created_at" IS NOT NEW."created_at" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'operator_machines'; END;
CREATE TRIGGER wb_src_rev_operatormachine_delete AFTER DELETE ON "OperatorMachine" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'operator_machines'; END;
CREATE TRIGGER wb_src_rev_materials_insert AFTER INSERT ON "Materials" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'materials'; END;
CREATE TRIGGER wb_src_rev_materials_update AFTER UPDATE ON "Materials" WHEN OLD."material_id" IS NOT NEW."material_id" OR OLD."name" IS NOT NEW."name" OR OLD."spec" IS NOT NEW."spec" OR OLD."unit" IS NOT NEW."unit" OR OLD."stock_qty" IS NOT NEW."stock_qty" OR OLD."status" IS NOT NEW."status" OR OLD."remark" IS NOT NEW."remark" OR OLD."created_at" IS NOT NEW."created_at" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'materials'; END;
CREATE TRIGGER wb_src_rev_materials_delete AFTER DELETE ON "Materials" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'materials'; END;
CREATE TRIGGER wb_src_rev_suppliers_insert AFTER INSERT ON "Suppliers" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'suppliers'; END;
CREATE TRIGGER wb_src_rev_suppliers_update AFTER UPDATE ON "Suppliers" WHEN OLD."supplier_id" IS NOT NEW."supplier_id" OR OLD."name" IS NOT NEW."name" OR OLD."default_ext_us" IS NOT NEW."default_ext_us" OR OLD."status" IS NOT NEW."status" OR OLD."remark" IS NOT NEW."remark" OR OLD."created_at" IS NOT NEW."created_at" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'suppliers'; END;
CREATE TRIGGER wb_src_rev_suppliers_delete AFTER DELETE ON "Suppliers" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'suppliers'; END;
CREATE TRIGGER wb_src_rev_workcalendar_insert AFTER INSERT ON "WorkCalendar" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'work_calendar'; END;
CREATE TRIGGER wb_src_rev_workcalendar_update AFTER UPDATE ON "WorkCalendar" WHEN OLD."date" IS NOT NEW."date" OR OLD."day_type" IS NOT NEW."day_type" OR OLD."efficiency_bp" IS NOT NEW."efficiency_bp" OR OLD."allow_normal" IS NOT NEW."allow_normal" OR OLD."allow_urgent" IS NOT NEW."allow_urgent" OR OLD."remark" IS NOT NEW."remark" OR OLD."periods_json" IS NOT NEW."periods_json" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'work_calendar'; END;
CREATE TRIGGER wb_src_rev_workcalendar_delete AFTER DELETE ON "WorkCalendar" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'work_calendar'; END;
CREATE TRIGGER wb_src_rev_operatorcalendar_insert AFTER INSERT ON "OperatorCalendar" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'operator_calendar'; END;
CREATE TRIGGER wb_src_rev_operatorcalendar_update AFTER UPDATE ON "OperatorCalendar" WHEN OLD."operator_id" IS NOT NEW."operator_id" OR OLD."date" IS NOT NEW."date" OR OLD."day_type" IS NOT NEW."day_type" OR OLD."efficiency_bp" IS NOT NEW."efficiency_bp" OR OLD."allow_normal" IS NOT NEW."allow_normal" OR OLD."allow_urgent" IS NOT NEW."allow_urgent" OR OLD."remark" IS NOT NEW."remark" OR OLD."periods_json" IS NOT NEW."periods_json" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'operator_calendar'; END;
CREATE TRIGGER wb_src_rev_operatorcalendar_delete AFTER DELETE ON "OperatorCalendar" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'operator_calendar'; END;
CREATE TRIGGER wb_src_rev_workbenchoperatorprofiles_insert AFTER INSERT ON "WorkbenchOperatorProfiles" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_operator_profiles'; END;
CREATE TRIGGER wb_src_rev_workbenchoperatorprofiles_update AFTER UPDATE ON "WorkbenchOperatorProfiles" WHEN OLD."operator_id" IS NOT NEW."operator_id" OR OLD."shift_profile_id" IS NOT NEW."shift_profile_id" OR OLD."skills_declared" IS NOT NEW."skills_declared" OR OLD."inactive_reason" IS NOT NEW."inactive_reason" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_operator_profiles'; END;
CREATE TRIGGER wb_src_rev_workbenchoperatorprofiles_delete AFTER DELETE ON "WorkbenchOperatorProfiles" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_operator_profiles'; END;
CREATE TRIGGER wb_src_rev_workbenchsupplieroptypes_insert AFTER INSERT ON "WorkbenchSupplierOpTypes" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_supplier_op_types'; END;
CREATE TRIGGER wb_src_rev_workbenchsupplieroptypes_update AFTER UPDATE ON "WorkbenchSupplierOpTypes" WHEN OLD."supplier_id" IS NOT NEW."supplier_id" OR OLD."op_type_id" IS NOT NEW."op_type_id" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_supplier_op_types'; END;
CREATE TRIGGER wb_src_rev_workbenchsupplieroptypes_delete AFTER DELETE ON "WorkbenchSupplierOpTypes" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_supplier_op_types'; END;
CREATE TRIGGER wb_src_rev_workbenchsupplierprofiles_insert AFTER INSERT ON "WorkbenchSupplierProfiles" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_supplier_profiles'; END;
CREATE TRIGGER wb_src_rev_workbenchsupplierprofiles_update AFTER UPDATE ON "WorkbenchSupplierProfiles" WHEN OLD."supplier_id" IS NOT NEW."supplier_id" OR OLD."inactive_reason" IS NOT NEW."inactive_reason" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_supplier_profiles'; END;
CREATE TRIGGER wb_src_rev_workbenchsupplierprofiles_delete AFTER DELETE ON "WorkbenchSupplierProfiles" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_supplier_profiles'; END;
CREATE TRIGGER wb_src_rev_workbenchmachinegroups_insert AFTER INSERT ON "WorkbenchMachineGroups" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_machine_groups'; END;
CREATE TRIGGER wb_src_rev_workbenchmachinegroups_update AFTER UPDATE ON "WorkbenchMachineGroups" WHEN OLD."group_id" IS NOT NEW."group_id" OR OLD."name" IS NOT NEW."name" OR OLD."status" IS NOT NEW."status" OR OLD."remark" IS NOT NEW."remark" OR OLD."created_at" IS NOT NEW."created_at" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_machine_groups'; END;
CREATE TRIGGER wb_src_rev_workbenchmachinegroups_delete AFTER DELETE ON "WorkbenchMachineGroups" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_machine_groups'; END;
CREATE TRIGGER wb_src_rev_workbenchmachinegroupmembers_insert AFTER INSERT ON "WorkbenchMachineGroupMembers" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_machine_group_members'; END;
CREATE TRIGGER wb_src_rev_workbenchmachinegroupmembers_update AFTER UPDATE ON "WorkbenchMachineGroupMembers" WHEN OLD."machine_id" IS NOT NEW."machine_id" OR OLD."group_id" IS NOT NEW."group_id" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_machine_group_members'; END;
CREATE TRIGGER wb_src_rev_workbenchmachinegroupmembers_delete AFTER DELETE ON "WorkbenchMachineGroupMembers" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_machine_group_members'; END;
CREATE TRIGGER wb_src_rev_workbenchshiftprofiles_insert AFTER INSERT ON "WorkbenchShiftProfiles" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_shift_profiles'; END;
CREATE TRIGGER wb_src_rev_workbenchshiftprofiles_update AFTER UPDATE ON "WorkbenchShiftProfiles" WHEN OLD."profile_id" IS NOT NEW."profile_id" OR OLD."name" IS NOT NEW."name" OR OLD."anchor_date" IS NOT NEW."anchor_date" OR OLD."cycle_days" IS NOT NEW."cycle_days" OR OLD."status" IS NOT NEW."status" OR OLD."remark" IS NOT NEW."remark" OR OLD."created_at" IS NOT NEW."created_at" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_shift_profiles'; END;
CREATE TRIGGER wb_src_rev_workbenchshiftprofiles_delete AFTER DELETE ON "WorkbenchShiftProfiles" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_shift_profiles'; END;
CREATE TRIGGER wb_src_rev_workbenchshiftpatterndays_insert AFTER INSERT ON "WorkbenchShiftPatternDays" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_shift_pattern_days'; END;
CREATE TRIGGER wb_src_rev_workbenchshiftpatterndays_update AFTER UPDATE ON "WorkbenchShiftPatternDays" WHEN OLD."profile_id" IS NOT NEW."profile_id" OR OLD."day_offset" IS NOT NEW."day_offset" OR OLD."is_rest" IS NOT NEW."is_rest" OR OLD."periods_json" IS NOT NEW."periods_json" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_shift_pattern_days'; END;
CREATE TRIGGER wb_src_rev_workbenchshiftpatterndays_delete AFTER DELETE ON "WorkbenchShiftPatternDays" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_shift_pattern_days'; END;
CREATE TRIGGER wb_src_rev_workbenchcalendardefaults_insert AFTER INSERT ON "WorkbenchCalendarDefaults" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_calendar_defaults'; END;
CREATE TRIGGER wb_src_rev_workbenchcalendardefaults_update AFTER UPDATE ON "WorkbenchCalendarDefaults" WHEN OLD."singleton" IS NOT NEW."singleton" OR OLD."state_ref" IS NOT NEW."state_ref" OR OLD."revision" IS NOT NEW."revision" OR OLD."periods_json" IS NOT NEW."periods_json" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_calendar_defaults'; END;
CREATE TRIGGER wb_src_rev_workbenchcalendardefaults_delete AFTER DELETE ON "WorkbenchCalendarDefaults" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_calendar_defaults'; END;
CREATE TRIGGER wb_src_rev_workbenchoptypepolicies_insert AFTER INSERT ON "WorkbenchOpTypePolicies" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_op_type_policies'; END;
CREATE TRIGGER wb_src_rev_workbenchoptypepolicies_update AFTER UPDATE ON "WorkbenchOpTypePolicies" WHEN OLD."op_type_id" IS NOT NEW."op_type_id" OR OLD."default_merge_mode" IS NOT NEW."default_merge_mode" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_op_type_policies'; END;
CREATE TRIGGER wb_src_rev_workbenchoptypepolicies_delete AFTER DELETE ON "WorkbenchOpTypePolicies" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_op_type_policies'; END;
CREATE TRIGGER wb_src_rev_workbenchentityrefs_insert AFTER INSERT ON "WorkbenchEntityRefs" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_entity_refs'; END;
CREATE TRIGGER wb_src_rev_workbenchentityrefs_update AFTER UPDATE ON "WorkbenchEntityRefs" WHEN OLD."ref" IS NOT NEW."ref" OR OLD."kind" IS NOT NEW."kind" OR OLD."entity_key" IS NOT NEW."entity_key" OR OLD."revision" IS NOT NEW."revision" OR OLD."active" IS NOT NEW."active" OR OLD."created_at_utc" IS NOT NEW."created_at_utc" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_entity_refs'; END;
CREATE TRIGGER wb_src_rev_workbenchentityrefs_delete AFTER DELETE ON "WorkbenchEntityRefs" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_entity_refs'; END;
CREATE TRIGGER wb_src_rev_batches_insert AFTER INSERT ON "Batches" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'batches'; END;
CREATE TRIGGER wb_src_rev_batches_update AFTER UPDATE ON "Batches" WHEN OLD."batch_id" IS NOT NEW."batch_id" OR OLD."part_no" IS NOT NEW."part_no" OR OLD."part_name" IS NOT NEW."part_name" OR OLD."quantity" IS NOT NEW."quantity" OR OLD."due_date" IS NOT NEW."due_date" OR OLD."priority" IS NOT NEW."priority" OR OLD."ready_status" IS NOT NEW."ready_status" OR OLD."ready_date" IS NOT NEW."ready_date" OR OLD."remark" IS NOT NEW."remark" OR OLD."created_at" IS NOT NEW."created_at" OR OLD."updated_at" IS NOT NEW."updated_at" OR OLD."plan_code" IS NOT NEW."plan_code" OR OLD."pinned" IS NOT NEW."pinned" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'batches'; END;
CREATE TRIGGER wb_src_rev_batches_delete AFTER DELETE ON "Batches" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'batches'; END;
CREATE TRIGGER wb_src_rev_batchoperations_insert AFTER INSERT ON "BatchOperations" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'batch_operations'; END;
CREATE TRIGGER wb_src_rev_batchoperations_update AFTER UPDATE ON "BatchOperations" WHEN OLD."id" IS NOT NEW."id" OR OLD."op_code" IS NOT NEW."op_code" OR OLD."batch_id" IS NOT NEW."batch_id" OR OLD."piece_id" IS NOT NEW."piece_id" OR OLD."seq" IS NOT NEW."seq" OR OLD."op_type_id" IS NOT NEW."op_type_id" OR OLD."op_type_name" IS NOT NEW."op_type_name" OR OLD."source" IS NOT NEW."source" OR OLD."machine_id" IS NOT NEW."machine_id" OR OLD."operator_id" IS NOT NEW."operator_id" OR OLD."supplier_id" IS NOT NEW."supplier_id" OR OLD."setup_us" IS NOT NEW."setup_us" OR OLD."unit_us" IS NOT NEW."unit_us" OR OLD."ext_us" IS NOT NEW."ext_us" OR OLD."created_at" IS NOT NEW."created_at" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'batch_operations'; END;
CREATE TRIGGER wb_src_rev_batchoperations_delete AFTER DELETE ON "BatchOperations" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'batch_operations'; END;
CREATE TRIGGER wb_src_rev_batchexternalcontexts_insert AFTER INSERT ON "BatchExternalContexts" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'batch_external_contexts'; END;
CREATE TRIGGER wb_src_rev_batchexternalcontexts_update AFTER UPDATE ON "BatchExternalContexts" WHEN OLD."operation_id" IS NOT NEW."operation_id" OR OLD."part_no" IS NOT NEW."part_no" OR OLD."sequence" IS NOT NEW."sequence" OR OLD."template_operation_id" IS NOT NEW."template_operation_id" OR OLD."template_status" IS NOT NEW."template_status" OR OLD."group_id" IS NOT NEW."group_id" OR OLD."start_sequence" IS NOT NEW."start_sequence" OR OLD."end_sequence" IS NOT NEW."end_sequence" OR OLD."merge_mode" IS NOT NEW."merge_mode" OR OLD."total_us" IS NOT NEW."total_us" OR OLD."supplier_id" IS NOT NEW."supplier_id" OR OLD."group_ref" IS NOT NEW."group_ref" OR OLD."template_operation_ref" IS NOT NEW."template_operation_ref" OR OLD."origin" IS NOT NEW."origin" OR OLD."captured_at" IS NOT NEW."captured_at" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'batch_external_contexts'; END;
CREATE TRIGGER wb_src_rev_batchexternalcontexts_delete AFTER DELETE ON "BatchExternalContexts" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'batch_external_contexts'; END;
CREATE TRIGGER wb_src_rev_batchmaterials_insert AFTER INSERT ON "BatchMaterials" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'batch_materials'; END;
CREATE TRIGGER wb_src_rev_batchmaterials_update AFTER UPDATE ON "BatchMaterials" WHEN OLD."id" IS NOT NEW."id" OR OLD."batch_id" IS NOT NEW."batch_id" OR OLD."material_id" IS NOT NEW."material_id" OR OLD."required_qty" IS NOT NEW."required_qty" OR OLD."available_qty" IS NOT NEW."available_qty" OR OLD."ready_status" IS NOT NEW."ready_status" OR OLD."reviewed_batch_quantity" IS NOT NEW."reviewed_batch_quantity" OR OLD."quantity_review_required" IS NOT NEW."quantity_review_required" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'batch_materials'; END;
CREATE TRIGGER wb_src_rev_batchmaterials_delete AFTER DELETE ON "BatchMaterials" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'batch_materials'; END;
CREATE TRIGGER wb_src_rev_batchmaterialstages_insert AFTER INSERT ON "BatchMaterialStages" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'batch_material_stages'; END;
CREATE TRIGGER wb_src_rev_batchmaterialstages_update AFTER UPDATE ON "BatchMaterialStages" WHEN OLD."requirement_id" IS NOT NEW."requirement_id" OR OLD."operation_id" IS NOT NEW."operation_id" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'batch_material_stages'; END;
CREATE TRIGGER wb_src_rev_batchmaterialstages_delete AFTER DELETE ON "BatchMaterialStages" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'batch_material_stages'; END;
CREATE TRIGGER wb_src_rev_batchmaterialarrivals_insert AFTER INSERT ON "BatchMaterialArrivals" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'batch_material_arrivals'; END;
CREATE TRIGGER wb_src_rev_batchmaterialarrivals_update AFTER UPDATE ON "BatchMaterialArrivals" WHEN OLD."id" IS NOT NEW."id" OR OLD."requirement_id" IS NOT NEW."requirement_id" OR OLD."arrival_date" IS NOT NEW."arrival_date" OR OLD."quantity" IS NOT NEW."quantity" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'batch_material_arrivals'; END;
CREATE TRIGGER wb_src_rev_batchmaterialarrivals_delete AFTER DELETE ON "BatchMaterialArrivals" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'batch_material_arrivals'; END;
CREATE TRIGGER wb_src_rev_batchquantitysplits_insert AFTER INSERT ON "BatchQuantitySplits" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'batch_quantity_splits'; END;
CREATE TRIGGER wb_src_rev_batchquantitysplits_update AFTER UPDATE ON "BatchQuantitySplits" WHEN OLD."id" IS NOT NEW."id" OR OLD."source_batch_id" IS NOT NEW."source_batch_id" OR OLD."child_batch_id" IS NOT NEW."child_batch_id" OR OLD."original_quantity" IS NOT NEW."original_quantity" OR OLD."split_quantity" IS NOT NEW."split_quantity" OR OLD."allocation_date" IS NOT NEW."allocation_date" OR OLD."created_at" IS NOT NEW."created_at" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'batch_quantity_splits'; END;
CREATE TRIGGER wb_src_rev_batchquantitysplits_delete AFTER DELETE ON "BatchQuantitySplits" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'batch_quantity_splits'; END;
CREATE TRIGGER wb_src_rev_workbenchtemplatelineageorigins_insert AFTER INSERT ON "WorkbenchTemplateLineageOrigins" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_template_lineage'; END;
CREATE TRIGGER wb_src_rev_workbenchtemplatelineageorigins_update AFTER UPDATE ON "WorkbenchTemplateLineageOrigins" WHEN OLD."instance_modified" IS NOT NEW."instance_modified" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'workbench_template_lineage'; END;
CREATE TRIGGER wb_src_rev_schedulehistory_insert AFTER INSERT ON "ScheduleHistory" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_history'; END;
CREATE TRIGGER wb_src_rev_schedulehistory_update AFTER UPDATE ON "ScheduleHistory" WHEN OLD."version" IS NOT NEW."version" OR OLD."plan_ref" IS NOT NEW."plan_ref" OR OLD."schedule_time" IS NOT NEW."schedule_time" OR OLD."adopted_at" IS NOT NEW."adopted_at" OR OLD."batch_count" IS NOT NEW."batch_count" OR OLD."op_count" IS NOT NEW."op_count" OR OLD."request_key" IS NOT NEW."request_key" OR OLD."declared_operator" IS NOT NEW."declared_operator" OR OLD."application_operator" IS NOT NEW."application_operator" OR OLD."reason" IS NOT NEW."reason" OR OLD."source_kind" IS NOT NEW."source_kind" OR OLD."source_ref" IS NOT NEW."source_ref" OR OLD."source_label" IS NOT NEW."source_label" OR OLD."run_ref" IS NOT NEW."run_ref" OR OLD."draft_ref" IS NOT NEW."draft_ref" OR OLD."accepted_at" IS NOT NEW."accepted_at" OR OLD."finished_at" IS NOT NEW."finished_at" OR OLD."algorithm_json" IS NOT NEW."algorithm_json" OR OLD."baseline_version" IS NOT NEW."baseline_version" OR OLD."baseline_ref" IS NOT NEW."baseline_ref" OR OLD."baseline_kind" IS NOT NEW."baseline_kind" OR OLD."baseline_captured_at" IS NOT NEW."baseline_captured_at" OR OLD."baseline_captured_task_count" IS NOT NEW."baseline_captured_task_count" OR OLD."material_policy_json" IS NOT NEW."material_policy_json" OR OLD."operation_effort_json" IS NOT NEW."operation_effort_json" OR OLD."plan_start_time" IS NOT NEW."plan_start_time" OR OLD."plan_end_time" IS NOT NEW."plan_end_time" OR OLD."end_includes_point" IS NOT NEW."end_includes_point" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_history'; END;
CREATE TRIGGER wb_src_rev_schedulehistory_delete AFTER DELETE ON "ScheduleHistory" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_history'; END;
CREATE TRIGGER wb_src_rev_scheduleversionbatches_insert AFTER INSERT ON "ScheduleVersionBatches" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_history'; END;
CREATE TRIGGER wb_src_rev_scheduleversionbatches_update AFTER UPDATE ON "ScheduleVersionBatches" WHEN OLD."version" IS NOT NEW."version" OR OLD."batch_ref" IS NOT NEW."batch_ref" OR OLD."batch_id" IS NOT NEW."batch_id" OR OLD."plan_code" IS NOT NEW."plan_code" OR OLD."part_no" IS NOT NEW."part_no" OR OLD."part_name" IS NOT NEW."part_name" OR OLD."quantity" IS NOT NEW."quantity" OR OLD."due_date" IS NOT NEW."due_date" OR OLD."priority" IS NOT NEW."priority" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_history'; END;
CREATE TRIGGER wb_src_rev_scheduleversionbatches_delete AFTER DELETE ON "ScheduleVersionBatches" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_history'; END;
CREATE TRIGGER wb_src_rev_scheduledeferredoperations_insert AFTER INSERT ON "ScheduleDeferredOperations" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_history'; END;
CREATE TRIGGER wb_src_rev_scheduledeferredoperations_update AFTER UPDATE ON "ScheduleDeferredOperations" WHEN OLD."version" IS NOT NEW."version" OR OLD."operation_ref" IS NOT NEW."operation_ref" OR OLD."op_code" IS NOT NEW."op_code" OR OLD."batch_ref" IS NOT NEW."batch_ref" OR OLD."batch_id" IS NOT NEW."batch_id" OR OLD."seq" IS NOT NEW."seq" OR OLD."piece_id" IS NOT NEW."piece_id" OR OLD."op_type_name" IS NOT NEW."op_type_name" OR OLD."op_type_ref" IS NOT NEW."op_type_ref" OR OLD."op_type_label" IS NOT NEW."op_type_label" OR OLD."source" IS NOT NEW."source" OR OLD."setup_us" IS NOT NEW."setup_us" OR OLD."unit_us" IS NOT NEW."unit_us" OR OLD."ext_us" IS NOT NEW."ext_us" OR OLD."quantity" IS NOT NEW."quantity" OR OLD."batch_quantity" IS NOT NEW."batch_quantity" OR OLD."quantity_basis" IS NOT NEW."quantity_basis" OR OLD."quantity_reason" IS NOT NEW."quantity_reason" OR OLD."supplier_id" IS NOT NEW."supplier_id" OR OLD."supplier_ref" IS NOT NEW."supplier_ref" OR OLD."supplier_label" IS NOT NEW."supplier_label" OR OLD."reason" IS NOT NEW."reason" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_history'; END;
CREATE TRIGGER wb_src_rev_scheduledeferredoperations_delete AFTER DELETE ON "ScheduleDeferredOperations" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_history'; END;
CREATE TRIGGER wb_src_rev_schedulebatchwithdrawals_insert AFTER INSERT ON "ScheduleBatchWithdrawals" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_history'; END;
CREATE TRIGGER wb_src_rev_schedulefrozensegments_insert AFTER INSERT ON "ScheduleFrozenSegments" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_history'; END;
CREATE TRIGGER wb_src_rev_schedulefrozensegments_update AFTER UPDATE ON "ScheduleFrozenSegments" WHEN OLD."version" IS NOT NEW."version" OR OLD."operation_ref" IS NOT NEW."operation_ref" OR OLD."segment_index" IS NOT NEW."segment_index" OR OLD."start_us" IS NOT NEW."start_us" OR OLD."end_us" IS NOT NEW."end_us" OR OLD."machine_ref" IS NOT NEW."machine_ref" OR OLD."machine_label" IS NOT NEW."machine_label" OR OLD."operator_ref" IS NOT NEW."operator_ref" OR OLD."operator_label" IS NOT NEW."operator_label" OR OLD."report_ref" IS NOT NEW."report_ref" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_history'; END;
CREATE TRIGGER wb_src_rev_schedulefrozensegments_delete AFTER DELETE ON "ScheduleFrozenSegments" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_history'; END;
CREATE TRIGGER wb_src_rev_scheduleversionrelations_insert AFTER INSERT ON "ScheduleVersionRelations" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_history'; END;
CREATE TRIGGER wb_src_rev_scheduleversionrelations_update AFTER UPDATE ON "ScheduleVersionRelations" WHEN OLD."version" IS NOT NEW."version" OR OLD."predecessor_refs_json" IS NOT NEW."predecessor_refs_json" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_history'; END;
CREATE TRIGGER wb_src_rev_scheduleversionrelations_delete AFTER DELETE ON "ScheduleVersionRelations" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_history'; END;
CREATE TRIGGER wb_src_rev_schedulecriticalchain_insert AFTER INSERT ON "ScheduleCriticalChain" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_history'; END;
CREATE TRIGGER wb_src_rev_schedulecriticalchain_update AFTER UPDATE ON "ScheduleCriticalChain" WHEN OLD."version" IS NOT NEW."version" OR OLD."critical_task_refs_json" IS NOT NEW."critical_task_refs_json" OR OLD."critical_edges_json" IS NOT NEW."critical_edges_json" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_history'; END;
CREATE TRIGGER wb_src_rev_schedulecriticalchain_delete AFTER DELETE ON "ScheduleCriticalChain" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_history'; END;
CREATE TRIGGER wb_src_rev_scheduleconfig_insert AFTER INSERT ON "ScheduleConfig" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_config'; END;
CREATE TRIGGER wb_src_rev_scheduleconfig_update AFTER UPDATE ON "ScheduleConfig" WHEN OLD."id" IS NOT NEW."id" OR OLD."config_key" IS NOT NEW."config_key" OR OLD."config_value" IS NOT NEW."config_value" OR OLD."description" IS NOT NEW."description" OR OLD."updated_at" IS NOT NEW."updated_at" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_config'; END;
CREATE TRIGGER wb_src_rev_scheduleconfig_delete AFTER DELETE ON "ScheduleConfig" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_config'; END;
CREATE TRIGGER wb_src_rev_workbenchproductionreports_insert AFTER INSERT ON "WorkbenchProductionReports" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'execution_ledger'; END;
CREATE TRIGGER wb_src_rev_workbenchproductionreports_update AFTER UPDATE ON "WorkbenchProductionReports" WHEN OLD."current_revision_ref" IS NOT NEW."current_revision_ref" OR OLD."revision_count" IS NOT NEW."revision_count" OR OLD."voided" IS NOT NEW."voided" OR OLD."actual_start" IS NOT NEW."actual_start" OR OLD."actual_end" IS NOT NEW."actual_end" OR OLD."completed_quantity" IS NOT NEW."completed_quantity" OR OLD."effective_processing_hours" IS NOT NEW."effective_processing_hours" OR OLD."actual_machine_ref" IS NOT NEW."actual_machine_ref" OR OLD."actual_operator_ref" IS NOT NEW."actual_operator_ref" OR OLD."remark" IS NOT NEW."remark" OR OLD."current_local_operator" IS NOT NEW."current_local_operator" OR OLD."current_declared_operator" IS NOT NEW."current_declared_operator" OR OLD."temporary_cover" IS NOT NEW."temporary_cover" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'execution_ledger'; END;
CREATE TRIGGER wb_src_rev_workbenchproductionreportrevisions_insert AFTER INSERT ON "WorkbenchProductionReportRevisions" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'execution_ledger'; END;
CREATE TRIGGER wb_src_rev_workbenchproductionreportvoids_insert AFTER INSERT ON "WorkbenchProductionReportVoids" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'execution_ledger'; END;
CREATE TRIGGER wb_src_rev_operationexecutionstates_insert AFTER INSERT ON "OperationExecutionStates" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'execution_ledger'; END;
CREATE TRIGGER wb_src_rev_operationexecutionstates_update AFTER UPDATE ON "OperationExecutionStates" WHEN OLD."operation_ref" IS NOT NEW."operation_ref" OR OLD."active_report_count" IS NOT NEW."active_report_count" OR OLD."known_completed_quantity" IS NOT NEW."known_completed_quantity" OR OLD."unknown_quantity_count" IS NOT NEW."unknown_quantity_count" OR OLD."internal_complete_flag" IS NOT NEW."internal_complete_flag" OR OLD."external_complete_flag" IS NOT NEW."external_complete_flag" OR OLD."any_actual_end" IS NOT NEW."any_actual_end" OR OLD."first_actual_start" IS NOT NEW."first_actual_start" OR OLD."max_actual_end" IS NOT NEW."max_actual_end" OR OLD."known_effective_hours_text" IS NOT NEW."known_effective_hours_text" OR OLD."unknown_hour_count" IS NOT NEW."unknown_hour_count" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'execution_ledger'; END;
CREATE TRIGGER wb_src_rev_operationexecutionstates_delete AFTER DELETE ON "OperationExecutionStates" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'execution_ledger'; END;
CREATE TRIGGER wb_src_rev_operationexecutionpauses_insert AFTER INSERT ON "OperationExecutionPauses" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'execution_ledger'; END;
CREATE TRIGGER wb_src_rev_operationexecutionpauses_update AFTER UPDATE ON "OperationExecutionPauses" WHEN OLD."closed_at" IS NOT NEW."closed_at" OR OLD."closed_kind" IS NOT NEW."closed_kind" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'execution_ledger'; END;
CREATE TRIGGER wb_src_rev_operationfinishestimates_insert AFTER INSERT ON "OperationFinishEstimates" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'execution_ledger'; END;
CREATE TRIGGER wb_src_rev_operationfinishestimates_update AFTER UPDATE ON "OperationFinishEstimates" WHEN OLD."operation_ref" IS NOT NEW."operation_ref" OR OLD."estimated_finish_at" IS NOT NEW."estimated_finish_at" OR OLD."updated_at" IS NOT NEW."updated_at" OR OLD."local_operator" IS NOT NEW."local_operator" OR OLD."declared_operator" IS NOT NEW."declared_operator" OR OLD."request_key" IS NOT NEW."request_key" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'execution_ledger'; END;
CREATE TRIGGER wb_src_rev_operationfinishestimates_delete AFTER DELETE ON "OperationFinishEstimates" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'execution_ledger'; END;
CREATE TRIGGER wb_src_rev_workbenchoutsourcingmembers_insert AFTER INSERT ON "WorkbenchOutsourcingMembers" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'outsourcing'; END;
CREATE TRIGGER wb_src_rev_workbenchoutsourcingreceipts_insert AFTER INSERT ON "WorkbenchOutsourcingReceipts" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'outsourcing'; END;
CREATE TRIGGER wb_src_rev_workbenchoutsourcingreceipts_update AFTER UPDATE ON "WorkbenchOutsourcingReceipts" WHEN OLD."latest_fact_ref" IS NOT NEW."latest_fact_ref" OR OLD."history_count" IS NOT NEW."history_count" OR OLD."sent" IS NOT NEW."sent" OR OLD."planned" IS NOT NEW."planned" OR OLD."returned" IS NOT NEW."returned" OR OLD."confirmed_state" IS NOT NEW."confirmed_state" OR OLD."declared_operator" IS NOT NEW."declared_operator" OR OLD."local_operator" IS NOT NEW."local_operator" OR OLD."reason" IS NOT NEW."reason" OR OLD."recorded_at" IS NOT NEW."recorded_at" OR OLD."returned_quantity" IS NOT NEW."returned_quantity" OR OLD."last_arrival_at" IS NOT NEW."last_arrival_at" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'outsourcing'; END;
CREATE TRIGGER wb_src_rev_workbenchoutsourcingfacts_insert AFTER INSERT ON "WorkbenchOutsourcingFacts" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'outsourcing'; END;
CREATE TRIGGER wb_src_rev_workbenchdashboarditems_insert AFTER INSERT ON "WorkbenchDashboardItems" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'dashboard_items'; END;
CREATE TRIGGER wb_src_rev_workbenchdashboarddowntimerefs_insert AFTER INSERT ON "WorkbenchDashboardDowntimeRefs" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'dashboard_items'; END;
CREATE TRIGGER wb_src_rev_workbenchdashboarddowntimerefs_update AFTER UPDATE ON "WorkbenchDashboardDowntimeRefs" WHEN OLD."ref" IS NOT NEW."ref" OR OLD."source_id" IS NOT NEW."source_id" OR OLD."active" IS NOT NEW."active" OR OLD."revision" IS NOT NEW."revision" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'dashboard_items'; END;
CREATE TRIGGER wb_src_rev_workbenchdashboardstates_insert AFTER INSERT ON "WorkbenchDashboardStates" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'dashboard_handling'; END;
CREATE TRIGGER wb_src_rev_workbenchdashboardstates_update AFTER UPDATE ON "WorkbenchDashboardStates" WHEN OLD."revision" IS NOT NEW."revision" OR OLD."handling_json" IS NOT NEW."handling_json" OR OLD."updated_at" IS NOT NEW."updated_at" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'dashboard_handling'; END;
CREATE TRIGGER wb_src_rev_workbenchdashboardhistory_insert AFTER INSERT ON "WorkbenchDashboardHistory" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'dashboard_handling'; END;
CREATE TRIGGER wb_src_rev_workbenchrunjobs_insert AFTER INSERT ON "WorkbenchRunJobs" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'run_jobs'; END;
CREATE TRIGGER wb_src_rev_workbenchrunjobs_update AFTER UPDATE ON "WorkbenchRunJobs" WHEN OLD."state" IS NOT NEW."state" OR OLD."executor_ref" IS NOT NEW."executor_ref" OR OLD."started_at" IS NOT NEW."started_at" OR OLD."finished_at" IS NOT NEW."finished_at" OR OLD."error_json" IS NOT NEW."error_json" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'run_jobs'; END;
CREATE TRIGGER wb_src_rev_workbenchtrialdrafts_insert AFTER INSERT ON "WorkbenchTrialDrafts" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'trial_records'; END;
CREATE TRIGGER wb_src_rev_workbenchtrialdrafts_update AFTER UPDATE ON "WorkbenchTrialDrafts" WHEN OLD."revision" IS NOT NEW."revision" OR OLD."status" IS NOT NEW."status" OR OLD."validation_json" IS NOT NEW."validation_json" OR OLD."updated_at" IS NOT NEW."updated_at" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'trial_records'; END;
CREATE TRIGGER wb_src_rev_workbenchtrialrows_insert AFTER INSERT ON "WorkbenchTrialRows" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'trial_records'; END;
CREATE TRIGGER wb_src_rev_workbenchtrialrows_update AFTER UPDATE ON "WorkbenchTrialRows" WHEN OLD."current_json" IS NOT NEW."current_json" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'trial_records'; END;
CREATE TRIGGER wb_src_rev_workbenchtrialchanges_insert AFTER INSERT ON "WorkbenchTrialChanges" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'trial_records'; END;
CREATE TRIGGER wb_src_rev_workbenchtrialscenarios_insert AFTER INSERT ON "WorkbenchTrialScenarios" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'trial_records'; END;
CREATE TRIGGER wb_src_rev_workbenchtrialscenariorows_insert AFTER INSERT ON "WorkbenchTrialScenarioRows" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'trial_records'; END;
CREATE TRIGGER wb_src_rev_schedule_rows_insert AFTER INSERT ON "Schedule" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_rows'; END;
CREATE TRIGGER wb_src_rev_schedule_rows_update AFTER UPDATE ON "Schedule" WHEN OLD."id" IS NOT NEW."id" OR OLD."version" IS NOT NEW."version" OR OLD."task_ref" IS NOT NEW."task_ref" OR OLD."op_id" IS NOT NEW."op_id" OR OLD."op_code" IS NOT NEW."op_code" OR OLD."operation_ref" IS NOT NEW."operation_ref" OR OLD."start_time" IS NOT NEW."start_time" OR OLD."end_time" IS NOT NEW."end_time" OR OLD."start_us" IS NOT NEW."start_us" OR OLD."end_us" IS NOT NEW."end_us" OR OLD."is_point_event" IS NOT NEW."is_point_event" OR OLD."batch_id" IS NOT NEW."batch_id" OR OLD."batch_priority" IS NOT NEW."batch_priority" OR OLD."piece_id" IS NOT NEW."piece_id" OR OLD."seq" IS NOT NEW."seq" OR OLD."op_type_name" IS NOT NEW."op_type_name" OR OLD."op_type_ref" IS NOT NEW."op_type_ref" OR OLD."op_type_label" IS NOT NEW."op_type_label" OR OLD."source" IS NOT NEW."source" OR OLD."setup_us" IS NOT NEW."setup_us" OR OLD."unit_us" IS NOT NEW."unit_us" OR OLD."quantity" IS NOT NEW."quantity" OR OLD."remaining_quantity" IS NOT NEW."remaining_quantity" OR OLD."batch_quantity" IS NOT NEW."batch_quantity" OR OLD."quantity_basis" IS NOT NEW."quantity_basis" OR OLD."quantity_reason" IS NOT NEW."quantity_reason" OR OLD."machine_id" IS NOT NEW."machine_id" OR OLD."machine_ref" IS NOT NEW."machine_ref" OR OLD."machine_label" IS NOT NEW."machine_label" OR OLD."operator_id" IS NOT NEW."operator_id" OR OLD."operator_ref" IS NOT NEW."operator_ref" OR OLD."operator_label" IS NOT NEW."operator_label" OR OLD."supplier_id" IS NOT NEW."supplier_id" OR OLD."supplier_ref" IS NOT NEW."supplier_ref" OR OLD."supplier_label" IS NOT NEW."supplier_label" OR OLD."retention_reason" IS NOT NEW."retention_reason" OR OLD."basis_kind" IS NOT NEW."basis_kind" OR OLD."entry_report_ref" IS NOT NEW."entry_report_ref" OR OLD."exit_report_ref" IS NOT NEW."exit_report_ref" OR OLD."pause_ref" IS NOT NEW."pause_ref" OR OLD."first_actual_start_us" IS NOT NEW."first_actual_start_us" OR OLD."created_at" IS NOT NEW."created_at" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_rows'; END;
CREATE TRIGGER wb_src_rev_schedule_rows_delete AFTER DELETE ON "Schedule" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_rows'; END;
CREATE TRIGGER wb_src_rev_schedule_references_insert AFTER INSERT ON "Schedule" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_references'; END;
CREATE TRIGGER wb_src_rev_schedule_references_update AFTER UPDATE ON "Schedule" WHEN OLD."op_id" IS NOT NEW."op_id" OR OLD."operation_ref" IS NOT NEW."operation_ref" OR OLD."version" IS NOT NEW."version" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_references'; END;
CREATE TRIGGER wb_src_rev_schedule_references_delete AFTER DELETE ON "Schedule" BEGIN UPDATE WorkbenchSourceRevisions SET revision = revision + 1 WHERE source_key = 'schedule_references'; END;
CREATE INDEX idx_batch_materials_batch ON BatchMaterials(batch_id);
CREATE INDEX idx_batch_operations_supplier ON BatchOperations(supplier_id);
CREATE INDEX idx_batch_operations_op_type ON BatchOperations(op_type_id);
CREATE INDEX idx_batch_operations_machine ON BatchOperations(machine_id);
CREATE INDEX idx_batch_operations_operator ON BatchOperations(operator_id);
CREATE INDEX idx_part_operations_supplier ON PartOperations(supplier_id);
CREATE INDEX idx_part_operations_op_type ON PartOperations(op_type_id);
CREATE INDEX idx_schedule_planned_op_ver ON Schedule(operation_ref, version) WHERE basis_kind = 'planned' AND retention_reason != 'wip_continuation';
CREATE INDEX idx_schedule_planned_machine_spans ON Schedule(version, machine_id, end_us, start_us) WHERE basis_kind = 'planned' AND is_point_event = 0;
CREATE INDEX idx_wb_exec_reports_active_end ON WorkbenchProductionReports(actual_end, operation_ref) WHERE voided = 0;
CREATE INDEX idx_wb_run_accepted_sort ON WorkbenchRunJobs(substr(accepted_at,1,19),substr(accepted_at || '0000000',21,6),run_ref);
CREATE INDEX idx_wb_run_started_sort ON WorkbenchRunJobs(substr(started_at,1,19),substr(started_at || '0000000',21,6),run_ref);
CREATE INDEX idx_wb_run_finished_sort ON WorkbenchRunJobs(substr(finished_at,1,19),substr(finished_at || '0000000',21,6),run_ref);
CREATE INDEX idx_material_stage_operation ON BatchMaterialStages(operation_id);
INSERT INTO WorkbenchExecutionLedgerClock(singleton, next_report_no) VALUES (1, 1);
INSERT INTO WorkbenchSourceRevisions(source_key, revision) VALUES ('parts', 1), ('part_operations', 1), ('external_groups', 1), ('op_types', 1), ('machines', 1), ('machine_op_types', 1), ('machine_downtimes', 1), ('operators', 1), ('operator_skills', 1), ('operator_machines', 1), ('materials', 1), ('suppliers', 1), ('work_calendar', 1), ('operator_calendar', 1), ('workbench_operator_profiles', 1), ('workbench_supplier_op_types', 1), ('workbench_supplier_profiles', 1), ('workbench_machine_groups', 1), ('workbench_machine_group_members', 1), ('workbench_shift_profiles', 1), ('workbench_shift_pattern_days', 1), ('workbench_calendar_defaults', 1), ('workbench_op_type_policies', 1), ('workbench_entity_refs', 1), ('batches', 1), ('batch_operations', 1), ('batch_external_contexts', 1), ('batch_materials', 1), ('batch_material_stages', 1), ('batch_material_arrivals', 1), ('batch_quantity_splits', 1), ('workbench_template_lineage', 1), ('schedule_history', 1), ('schedule_config', 1), ('execution_ledger', 1), ('outsourcing', 1), ('dashboard_items', 1), ('dashboard_handling', 1), ('run_jobs', 1), ('trial_records', 1), ('schedule_rows', 1), ('schedule_references', 1);
