"""配温算法与 Flask 路由的自测（不依赖网络，使用临时数据库）。

运行方式（本机无 pip 时把 Flask 放到 PYTHONPATH）：
    PYTHONPATH=/tmp/pylibs python3 -m unittest discover -s tests -v
"""
import json
import tempfile
import unittest
from pathlib import Path

from app import db
from app.kiln import (
    Tile, evaluate_groups, intersect_ranges, recheck_after_removal,
    removal_plan, run_groups_at, solve, tile_feasible_range,
)

OFFSETS = {"上层": -15, "中层": 0, "下层": 20}
BOUNDS = (1200, 1260)


def make_tiles(removed: set[int] | None = None) -> list[Tile]:
    """与 db.SEED_TILES 同构的内存试片集合，id 与编号尾号对齐。"""
    removed = removed or set()
    raw = [
        (101, "G1 青瓷组", "粉青",   1195, 1215, "上层"),
        (102, "G1 青瓷组", "梅子青", 1210, 1230, "中层"),
        (201, "G2 郎窑红组", "郎窑红", 1220, 1240, "中层"),
        (202, "G2 郎窑红组", "祭红",   1240, 1260, "下层"),
        (301, "G3 天目组", "油滴天目", 1245, 1255, "中层"),
        (302, "G3 天目组", "玳瑁天目", 1265, 1275, "下层"),
        (401, "G4 白瓷组", "甜白", 1200, 1220, "上层"),
        (402, "G4 白瓷组", "象牙白", 1195, 1225, "上层"),
        (501, "G5 花釉组", "窑变花釉", 1215, 1240, "下层"),
        (502, "G5 花釉组", "茶叶末",   1210, 1245, "下层"),
        (601, "G6 钧釉组", "玫瑰紫", 1210, 1220, "上层"),
        (602, "G6 钧釉组", "海棠红", 1225, 1235, "中层"),
        (603, "G6 钧釉组", "天青",   1245, 1255, "下层"),
        (701, "G7 无光组", "无光白", 1180, 1190, "中层"),
        (702, "G7 无光组", "无光黑", 1250, 1260, "中层"),
    ]
    return [
        Tile(i, f"X-{i}", g, glaze, lo, hi, layer, i in removed,
             "2026-12-02T10:00:00" if i in removed else None, None)
        for i, g, glaze, lo, hi, layer in raw
    ]


class TestRangeMath(unittest.TestCase):
    def test_tile_range_uses_layer_offset(self):
        t = Tile(1, "X", "g", "z", 1200, 1230, "上层", False, None, None)
        self.assertEqual(tile_feasible_range(t, OFFSETS), (1215, 1245))
        t2 = Tile(2, "X", "g", "z", 1200, 1220, "下层", False, None, None)
        self.assertEqual(tile_feasible_range(t2, OFFSETS), (1180, 1200))

    def test_missing_layer_offset(self):
        t = Tile(1, "X", "g", "z", 1200, 1230, "顶层", False, None, None)
        self.assertIsNone(tile_feasible_range(t, OFFSETS))

    def test_intersect(self):
        self.assertEqual(intersect_ranges([(1, 5), (3, 7)]), (3, 5))
        self.assertIsNone(intersect_ranges([(1, 2), (3, 4)]))
        self.assertIsNone(intersect_ranges([]))

    def test_inclusive_endpoints(self):
        # 温区含端点：恰好落在边界也算达标
        tiles = make_tiles()
        keep, _ = run_groups_at(tiles, OFFSETS, 1230)
        self.assertIn("G1 青瓷组", keep)   # G1 上界 1230
        keep, _ = run_groups_at(tiles, OFFSETS, 1220)
        self.assertIn("G2 郎窑红组", keep)  # G2 下界 1220


class TestSolve(unittest.TestCase):
    def test_seed_groups_have_expected_feasible_ranges(self):
        info = evaluate_groups(make_tiles(), OFFSETS)
        self.assertEqual(info["G1 青瓷组"]["feasible"], (1210, 1230))
        self.assertEqual(info["G2 郎窑红组"]["feasible"], (1220, 1240))
        self.assertEqual(info["G3 天目组"]["feasible"], (1245, 1255))
        self.assertEqual(info["G6 钧釉组"]["feasible"], (1225, 1235))
        self.assertIsNone(info["G7 无光组"]["feasible"])  # 组内无交集

    def test_solve_two_optimal_intervals(self):
        result = solve(make_tiles(), OFFSETS, BOUNDS,
                       ["G1 青瓷组", "G2 郎窑红组"])
        self.assertTrue(result["feasible"])
        self.assertEqual(result["must_keep_range"], (1220, 1230))
        self.assertEqual(result["max_kept"], 4)
        intervals = [(lo, hi) for lo, hi, _, _ in result["intervals"]]
        # 1220（G5 加入）与 1225~1230（G6 加入）两个互斥的最优区间
        self.assertEqual(intervals, [(1220, 1220), (1225, 1230)])

    def test_solve_must_keep_impossible_intersection(self):
        result = solve(make_tiles(), OFFSETS, BOUNDS,
                       ["G2 郎窑红组", "G3 天目组"])
        self.assertFalse(result["feasible"])
        self.assertEqual(result["intervals"], [])
        self.assertIn("没有交集", result["reason"])

    def test_solve_incomplete_must_keep(self):
        tiles = make_tiles(removed={201})  # G2 缺一片
        result = solve(tiles, OFFSETS, BOUNDS, ["G2 郎窑红组"])
        self.assertFalse(result["feasible"])
        self.assertIn("不齐全", result["reason"])

    def test_solve_unknown_must_keep(self):
        result = solve(make_tiles(), OFFSETS, BOUNDS, ["不存在的组"])
        self.assertFalse(result["feasible"])

    def test_solve_must_range_outside_bounds(self):
        result = solve(make_tiles(), OFFSETS, (1300, 1320),
                       ["G1 青瓷组"])
        self.assertFalse(result["feasible"])
        self.assertIn("超出本炉", result["reason"])

    def test_no_must_keep_maximizes_all(self):
        result = solve(make_tiles(), OFFSETS, BOUNDS, [])
        self.assertTrue(result["feasible"])
        # 1230 时 G1,G2,G3,G4 共 4 组（G6 仅到 1235 但 G6 区间 1225~1235：
        # 1230 时 G6 也在 -> 校验具体值）
        best_at_1230 = {g for lo, hi, _, gs in result["intervals"]
                        if lo <= 1230 <= hi for g in gs}
        keep, _ = run_groups_at(make_tiles(), OFFSETS, 1230)
        self.assertEqual(best_at_1230, keep)


class TestRemovalPlanAndRecheck(unittest.TestCase):
    def test_plan_flags_drop_groups(self):
        plan = removal_plan(make_tiles(), OFFSETS, 1225)
        self.assertEqual(plan["keep_groups"],
                         ["G1 青瓷组", "G2 郎窑红组", "G4 白瓷组", "G6 钧釉组"])
        codes = {r["tile"].code for r in plan["to_remove"]}
        # G3(301/302)、G5(501/502)、G7(701/702) 共 6 片应取
        self.assertEqual(len(plan["to_remove"]), 6)
        self.assertIn("X-301", codes)
        self.assertIn("X-501", codes)
        self.assertIn("X-702", codes)
        self.assertEqual(
            {r["tile"].group_name for r in plan["to_remove"]},
            {"G3 天目组", "G5 花釉组", "G7 无光组"},
        )
    def test_cascade_when_group_becomes_incomplete(self):
        # 先取 G5 一片 -> 重核应提示 G5 另一片也必须取出
        tiles = make_tiles(removed={501})
        warnings = recheck_after_removal(tiles, OFFSETS)
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["group"], "G5 花釉组")
        self.assertEqual([t.id for t in warnings[0]["inside"]], [502])

    def test_plan_after_partial_removal_drops_whole_group(self):
        tiles = make_tiles(removed={501})
        plan = removal_plan(tiles, OFFSETS, 1225)
        self.assertIn("G5 花釉组", plan["drop_groups"])
        self.assertIn("G5 花釉组", plan["cascade_groups"])
        remaining = [r for r in plan["to_remove"] if r["tile"].id == 502]
        self.assertEqual(len(remaining), 1)

    def test_no_warning_when_all_groups_complete_or_empty(self):
        self.assertEqual(recheck_after_removal(make_tiles(), OFFSETS), [])
        tiles = make_tiles(removed={501, 502})  # 整组取空，窑内无残留
        self.assertEqual(recheck_after_removal(tiles, OFFSETS), [])


class TestFlaskRoutes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test.db"
        db.DB_PATH = self.db_path
        db.init_db(self.db_path)
        from app import create_app
        self.app = create_app()
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def test_pages_render(self):
        for url in ["/", "/settings", "/plan", "/removals", "/records", "/tiles"]:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, url)

    def test_full_workflow(self):
        # 1) 方案页应给出两个最优区间
        resp = self.client.get("/plan")
        self.assertIn("留组数最多：4 组".encode(), resp.data)
        self.assertIn("1225℃ ~ 1230℃".encode(), resp.data)

        # 2) 选温 1225（在最优区间内）
        resp = self.client.post("/plan/select", data={"temp": "1225"})
        self.assertEqual(resp.status_code, 302)

        # 3) 取片清单：6 片待取
        resp = self.client.get("/removals")
        self.assertEqual(resp.data.count(b'name="tile_ids"'), 6)

        # 4) 只登记 G5 的一片（H-501 -> id 9），应触发缺片组联动警告
        resp = self.client.post("/removals/register",
                                data={"tile_ids": ["9"], "note": "先取一片"})
        self.assertEqual(resp.status_code, 302)
        resp = self.client.get("/removals")
        self.assertIn("缺片组".encode(), resp.data)
        self.assertIn("H-502".encode(), resp.data)

        # 5) 取出记录保留
        resp = self.client.get("/records")
        self.assertIn("H-501".encode(), resp.data)

        # 6) G5 已不齐全，方案页仍可求解（必留组不含 G5）
        resp = self.client.get("/plan")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("最优设温区间".encode(), resp.data)

    def test_select_temp_rejected_when_must_keep_unmet(self):
        # 1260 下必留组 G1/G2 均不达标
        resp = self.client.post("/plan/select", data={"temp": "1260"})
        self.assertEqual(resp.status_code, 302)
        resp = self.client.get("/plan")
        self.assertIn("无法保住全部必留组".encode(), resp.data)

    def test_no_solution_keeps_removal_records(self):
        # 先登记一片取出（H-501 -> id 9），再制造无解
        self.client.post("/removals/register", data={"tile_ids": ["9"]})
        # 把必留组改成 G2+G3（无交集）-> 无解页
        conn = db.get_conn(self.db_path)
        db.set_setting(conn, "must_keep",
                       json.dumps(["G2 郎窑红组", "G3 天目组"], ensure_ascii=False))
        conn.commit()
        conn.close()
        resp = self.client.get("/plan")
        self.assertIn("无解".encode(), resp.data)
        self.assertIn("必留组无法全留".encode(), resp.data)
        # 先前登记的 H-501 取出记录仍在
        resp = self.client.get("/records")
        self.assertIn("H-501".encode(), resp.data)

    def test_settings_validation(self):
        resp = self.client.post("/settings", data={
            "temp_low": "1260", "temp_high": "1200",
            "offset_上层": "-15", "offset_中层": "0", "offset_下层": "20",
        }, follow_redirects=True)
        self.assertIn("下限不能大于上限".encode(), resp.data)

    def test_reset_restores_seed(self):
        self.client.post("/removals/register", data={"tile_ids": ["9"]})
        self.assertEqual(len(db.removal_log(db.get_conn(self.db_path))), 1)
        self.client.post("/tiles", data={"action": "reset"})
        self.assertEqual(db.removal_log(db.get_conn(self.db_path)), [])
        self.assertEqual(len(db.load_tiles(db.get_conn(self.db_path))), 15)


if __name__ == "__main__":
    unittest.main()
