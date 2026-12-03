"""SQLite 数据访问层：试片、炉况设置、取出记录。"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from .kiln import Tile

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "kiln.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS tiles (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    code       TEXT NOT NULL UNIQUE,      -- 试片编号（釉色对照试片）
    group_name TEXT NOT NULL,             -- 对照组名
    glaze      TEXT NOT NULL,             -- 釉色
    low        INTEGER NOT NULL,          -- 可接受实际温度下限（含端点）
    high       INTEGER NOT NULL,          -- 可接受实际温度上限（含端点）
    layer      TEXT NOT NULL,             -- 所在层
    note       TEXT
);

CREATE TABLE IF NOT EXISTS removals (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    tile_id    INTEGER NOT NULL REFERENCES tiles(id),
    removed_at TEXT NOT NULL,             -- ISO 时间戳
    note       TEXT
);

-- 单行 KV 表：本炉设温上下限、层温差 JSON、必留组 JSON、当前选温
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 查询用普通索引。注意：removals.tile_id 故意不加 UNIQUE 约束——
-- 历史库可能已存在并发写入的重复行，旧账需原样保留供展开核对；
-- 防重由 register_removal 的原子 INSERT ... WHERE NOT EXISTS 保证。
CREATE INDEX IF NOT EXISTS idx_removals_tile ON removals(tile_id);
"""

# ---- 演示数据 -------------------------------------------------------------
# 本炉设温上下限 1200~1260；层温差为各层相对设温的实测值（整数摄氏度）
SEED_SETTINGS = {
    "temp_low": "1200",
    "temp_high": "1260",
    "layer_offsets": '{"上层": -15, "中层": 0, "下层": 20}',
    "must_keep": '["G1 青瓷组", "G2 郎窑红组"]',
    "selected_temp": "",
}

# (编号, 对照组, 釉色, 实际温区下限, 实际温区上限, 层, 备注)
# 温区针对“所在层实际温度”；按下表温差换算到设温 T 后各组区间为：
#   G1[1210,1230] G2[1220,1240] G3[1245,1255] G4[1215,1235]
#   G5[1195,1220] G6[1225,1235] G7 无交集
SEED_TILES = [
    # G1 必留：上层片 T∈[1210,1230]，中层片 T∈[1210,1230] → 组区间[1210,1230]
    ("Q-101", "G1 青瓷组", "粉青",   1195, 1215, "上层", "标准对照"),
    ("Q-102", "G1 青瓷组", "梅子青", 1210, 1230, "中层", "标准对照"),
    # G2 必留：中层 T∈[1220,1240]，下层(+20) T∈[1220,1240] → 组区间[1220,1240]
    ("L-201", "G2 郎窑红组", "郎窑红", 1220, 1240, "中层", "牛毛纹对照"),
    ("L-202", "G2 郎窑红组", "祭红",   1240, 1260, "下层", "厚度加倍"),
    # G3：中层 T∈[1245,1255]，下层(+20) T∈[1245,1255] → 组区间[1245,1255]，与 G2 无交集
    ("T-301", "G3 天目组", "油滴天目", 1245, 1255, "中层", None),
    ("T-302", "G3 天目组", "玳瑁天目", 1265, 1275, "下层", None),
    # G4：两片均在上层(-15)，T 区间 [1215,1235] 与 [1210,1240] → 组区间[1215,1235]
    ("B-401", "G4 白瓷组", "甜白", 1200, 1220, "上层", None),
    ("B-402", "G4 白瓷组", "象牙白", 1195, 1225, "上层", None),
    # G5：两片均在下层(+20)，T 区间 [1195,1220] 与 [1190,1225] → 组区间[1195,1220]
    ("H-501", "G5 花釉组", "窑变花釉", 1215, 1240, "下层", None),
    ("H-502", "G5 花釉组", "茶叶末",   1210, 1245, "下层", None),
    # G6：三片跨三层，换算后 T 均为 [1225,1235] → 组区间[1225,1235]
    ("J-601", "G6 钧釉组", "玫瑰紫", 1210, 1220, "上层", None),
    ("J-602", "G6 钧釉组", "海棠红", 1225, 1235, "中层", None),
    ("J-603", "G6 钧釉组", "天青",   1245, 1255, "下层", None),
    # G7：同层两片温区对设温无交集 → 任何温度都不能整组达标
    ("W-701", "G7 无光组", "无光白", 1180, 1190, "中层", None),
    ("W-702", "G7 无光组", "无光黑", 1250, 1260, "中层", None),
]


def get_conn(db_path: Path | None = None) -> sqlite3.Connection:
    path = Path(db_path) if db_path else DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(db_path: Path | None = None, seed: bool = True) -> None:
    """建表；空库时写入演示数据。"""
    with get_conn(db_path) as conn:
        conn.executescript(SCHEMA)
        if seed and conn.execute("SELECT COUNT(*) FROM tiles").fetchone()[0] == 0:
            conn.executemany(
                "INSERT INTO tiles(code, group_name, glaze, low, high, layer, note)"
                " VALUES (?,?,?,?,?,?,?)",
                SEED_TILES,
            )
            conn.executemany(
                "INSERT OR IGNORE INTO settings(key, value) VALUES (?,?)",
                SEED_SETTINGS.items(),
            )


def reset_db(db_path: Path | None = None) -> None:
    """清空并恢复演示数据（同时清除取出记录）。"""
    path = Path(db_path) if db_path else DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    init_db(path, seed=True)


def load_tiles(conn: sqlite3.Connection) -> list[Tile]:
    """按实物加载试片：一片一行，无论它有几条取出记录。

    旧库可能因并发登记留下同一 tile_id 的多条 removals 行，
    这里按 tile 聚合（取最先入账时间），避免 JOIN 扇出把一片算成多片。
    """
    rows = conn.execute(
        "SELECT t.id, t.code, t.group_name, t.glaze, t.low, t.high, t.layer,"
        " t.note, r.removed_at AS removed_at"
        " FROM tiles t LEFT JOIN ("
        "   SELECT tile_id, MIN(removed_at) AS removed_at"
        "   FROM removals GROUP BY tile_id"
        " ) r ON r.tile_id = t.id"
        " ORDER BY t.group_name, t.code"
    ).fetchall()
    return [
        Tile(
            id=r["id"], code=r["code"], group_name=r["group_name"], glaze=r["glaze"],
            low=r["low"], high=r["high"], layer=r["layer"],
            removed=r["removed_at"] is not None, removed_at=r["removed_at"],
            note=r["note"],
        )
        for r in rows
    ]


def get_setting(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO settings(key, value) VALUES (?,?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def register_removal(conn: sqlite3.Connection, tile_id: int, note: str = "") -> bool:
    """登记一片试片的实际取出；该片已有记录（或试片不存在）则返回 False。

    单条 INSERT ... WHERE NOT EXISTS 语句：SQLite 会在写锁内原子执行，
    两位老师同时提交同一片时，后到的事务在锁释放后重新求值 WHERE，
    不会重复入账——不再依赖“先查后插”两步（并发下会双双通过检查）。
    """
    cur = conn.execute(
        "INSERT INTO removals(tile_id, removed_at, note)"
        " SELECT ?, ?, ?"
        " WHERE EXISTS (SELECT 1 FROM tiles WHERE id = ?)"
        " AND NOT EXISTS (SELECT 1 FROM removals WHERE tile_id = ?)",
        (tile_id, datetime.now().isoformat(timespec="seconds"), note,
         tile_id, tile_id),
    )
    return cur.rowcount > 0


def removal_log(conn: sqlite3.Connection) -> list[dict]:
    """取出记录：每片一笔，取出时间用最先入账的记录。

    旧账可能同片多笔（并发重复登记的历史数据）：原始行全部保留，
    放在 entries 里供页面展开核对各笔时间与备注。
    """
    rows = conn.execute(
        "SELECT r.id, r.tile_id, t.code, t.group_name, t.glaze, t.layer,"
        " r.removed_at, r.note"
        " FROM removals r JOIN tiles t ON t.id = r.tile_id"
        " ORDER BY r.tile_id, r.removed_at, r.id"
    ).fetchall()
    by_tile: dict[int, list[sqlite3.Row]] = {}
    for r in rows:
        by_tile.setdefault(r["tile_id"], []).append(r)
    logs = []
    for tile_id, entries in by_tile.items():
        first = entries[0]  # 已按 (removed_at, id) 升序 → 最先入账的一笔
        logs.append({
            "tile_id": tile_id,
            "code": first["code"],
            "group_name": first["group_name"],
            "glaze": first["glaze"],
            "layer": first["layer"],
            "removed_at": first["removed_at"],
            "note": first["note"],
            "entries": entries,            # 该片全部原始记录（含历史重复）
            "dup_count": len(entries),
        })
    logs.sort(key=lambda e: (e["removed_at"], e["tile_id"]), reverse=True)
    return logs
