"""陶艺配温 Flask 应用：炉况设置、最优设温区间求解、取片清单与取出登记。"""
from __future__ import annotations

import json

from flask import (
    Flask, flash, redirect, render_template, request, url_for,
)

from . import db
from .kiln import (
    evaluate_groups, removal_plan, recheck_after_removal, run_groups_at, solve,
    tile_feasible_range,
)


def create_app() -> Flask:
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "kiln-demo-secret"
    db.init_db()

    # ---------- 小工具 ----------
    def load_ctx():
        conn = db.get_conn()
        tiles = db.load_tiles(conn)
        offsets = json.loads(db.get_setting(conn, "layer_offsets", "{}"))
        bounds = (
            int(db.get_setting(conn, "temp_low", "0")),
            int(db.get_setting(conn, "temp_high", "0")),
        )
        must_keep = json.loads(db.get_setting(conn, "must_keep", "[]"))
        raw_sel = db.get_setting(conn, "selected_temp", "")
        selected_temp = int(raw_sel) if raw_sel else None
        return conn, tiles, offsets, bounds, must_keep, selected_temp

    def parse_offsets(form, layers):
        offsets, errors = {}, []
        for layer in layers:
            raw = form.get(f"offset_{layer}", "").strip()
            if raw == "":
                errors.append(f"缺少【{layer}】的实测温差")
                continue
            try:
                offsets[layer] = int(raw)
            except ValueError:
                errors.append(f"【{layer}】温差必须是整数摄氏度")
        return offsets, errors

    # ---------- 首页：总览 ----------
    @app.route("/")
    def index():
        conn, tiles, offsets, bounds, must_keep, selected_temp = load_ctx()
        info = evaluate_groups(tiles, offsets)
        missing_offsets = sorted({t.layer for t in tiles if t.layer not in offsets})
        logs = db.removal_log(conn)
        return render_template(
            "index.html",
            info=info, offsets=offsets, bounds=bounds, must_keep=must_keep,
            selected_temp=selected_temp, missing_offsets=missing_offsets,
            logs=logs, tile_count=len(tiles),
        )

    # ---------- 炉况设置 ----------
    @app.route("/settings", methods=["GET", "POST"])
    def settings_page():
        conn = db.get_conn()
        if request.method == "POST":
            errors = []
            try:
                low = int(request.form.get("temp_low", ""))
                high = int(request.form.get("temp_high", ""))
            except ValueError:
                low = high = None
                errors.append("设温上下限必须是整数摄氏度")
            if low is not None and low > high:
                errors.append("设温下限不能大于上限")

            layers = sorted({t.layer for t in db.load_tiles(conn)})
            offsets, off_errors = parse_offsets(request.form, layers)
            errors.extend(off_errors)

            group_names = sorted({t.group_name for t in db.load_tiles(conn)})
            picked = request.form.getlist("must_keep")
            unknown = [g for g in picked if g not in group_names]
            if unknown:
                errors.append("未知的必留组：" + "、".join(unknown))

            if errors:
                for e in errors:
                    flash(e, "error")
            else:
                db.set_setting(conn, "temp_low", str(low))
                db.set_setting(conn, "temp_high", str(high))
                db.set_setting(conn, "layer_offsets", json.dumps(offsets, ensure_ascii=False))
                db.set_setting(conn, "must_keep", json.dumps(picked, ensure_ascii=False))
                conn.commit()
                flash("炉况设置已保存", "ok")
                return redirect(url_for("settings_page"))

        tiles = db.load_tiles(conn)
        offsets = json.loads(db.get_setting(conn, "layer_offsets", "{}"))
        bounds = (
            db.get_setting(conn, "temp_low", ""),
            db.get_setting(conn, "temp_high", ""),
        )
        must_keep = json.loads(db.get_setting(conn, "must_keep", "[]"))
        layers = sorted({t.layer for t in tiles})
        group_names = sorted({t.group_name for t in tiles})
        return render_template(
            "settings.html", layers=layers, group_names=group_names,
            offsets=offsets, bounds=bounds, must_keep=must_keep,
        )

    # ---------- 求最优设温区间 ----------
    @app.route("/plan")
    def plan_page():
        conn, tiles, offsets, bounds, must_keep, selected_temp = load_ctx()
        missing = sorted({t.layer for t in tiles if t.layer not in offsets})
        result = None
        if missing:
            flash("以下层缺少实测温差，无法求解：" + "、".join(missing), "error")
        else:
            result = solve(tiles, offsets, bounds, must_keep)
        info = evaluate_groups(tiles, offsets)
        return render_template(
            "plan.html", result=result, info=info, must_keep=must_keep,
            bounds=bounds, offsets=offsets, selected_temp=selected_temp,
        )

    # ---------- 选温 ----------
    @app.post("/plan/select")
    def select_temp():
        conn, tiles, offsets, bounds, must_keep, _ = load_ctx()
        try:
            temp = int(request.form.get("temp", ""))
        except ValueError:
            flash("设温必须是整数摄氏度", "error")
            return redirect(url_for("plan_page"))
        if not (bounds[0] <= temp <= bounds[1]):
            flash(f"设温 {temp}℃ 超出本炉上下限 {bounds[0]}~{bounds[1]}℃", "error")
            return redirect(url_for("plan_page"))
        keep, _ = run_groups_at(tiles, offsets, temp)
        if not set(must_keep).issubset(keep):
            flash(f"设温 {temp}℃ 无法保住全部必留组，请在可行区间内选温", "error")
            return redirect(url_for("plan_page"))
        db.set_setting(conn, "selected_temp", str(temp))
        conn.commit()
        flash(f"已选设温 {temp}℃，可查看取片清单", "ok")
        return redirect(url_for("removals_page"))

    # ---------- 取片清单 + 取出登记 ----------
    @app.route("/removals", methods=["GET"])
    def removals_page():
        conn, tiles, offsets, bounds, must_keep, selected_temp = load_ctx()
        plan = None
        warnings = recheck_after_removal(tiles, offsets)
        info = evaluate_groups(tiles, offsets)
        if selected_temp is not None:
            plan = removal_plan(tiles, offsets, selected_temp)
        return render_template(
            "removals.html", plan=plan, bounds=bounds, offsets=offsets,
            selected_temp=selected_temp, warnings=warnings, info=info,
        )

    @app.post("/removals/register")
    def register():
        conn = db.get_conn()
        # 同一批清单里同一片可能被勾选多次（两位老师的清单部分重合）：
        # 先去重，同一片在本批只入账一次，其余尚未登记的片照常入账。
        ids = list(dict.fromkeys(request.form.getlist("tile_ids")))
        if not ids:
            flash("未勾选任何试片", "error")
            return redirect(url_for("removals_page"))
        note = request.form.get("note", "")
        new_codes, skipped_codes = [], []
        for raw in ids:
            try:
                tile_id = int(raw)
            except ValueError:
                continue
            row = conn.execute(
                "SELECT code FROM tiles WHERE id=?", (tile_id,)
            ).fetchone()
            if row is None:
                continue
            if db.register_removal(conn, tile_id, note=note):
                new_codes.append(row["code"])
            else:
                skipped_codes.append(row["code"])
        conn.commit()
        # 登记后立即重新核对
        tiles = db.load_tiles(conn)
        warnings = recheck_after_removal(
            tiles, json.loads(db.get_setting(conn, "layer_offsets", "{}"))
        )
        msg = f"本次新登记取出 {len(new_codes)} 片"
        if new_codes:
            msg += "（" + "、".join(new_codes) + "）"
        if skipped_codes:
            msg += ("；跳过 " + str(len(skipped_codes)) + " 片此前已登记："
                    + "、".join(skipped_codes))
        if warnings:
            groups = "、".join(w["group"] for w in warnings)
            flash(
                msg + "。重新核对发现缺片组（" + groups + "）仍有试片在窑，"
                "按规则这些试片也须取出，请在下方清单继续登记。",
                "warn",
            )
        else:
            flash(msg + "，重新核对通过：窑内不存在缺片组", "ok")
        return redirect(url_for("removals_page"))

    # ---------- 取出记录 ----------
    @app.route("/records")
    def records_page():
        conn = db.get_conn()
        logs = db.removal_log(conn)
        return render_template("records.html", logs=logs)

    # ---------- 试片管理 ----------
    @app.route("/tiles", methods=["GET", "POST"])
    def tiles_page():
        conn = db.get_conn()
        if request.method == "POST":
            action = request.form.get("action", "")
            if action == "add":
                try:
                    low = int(request.form["low"])
                    high = int(request.form["high"])
                except (KeyError, ValueError):
                    flash("温区上下限必须是整数", "error")
                    return redirect(url_for("tiles_page"))
                if low > high:
                    flash("温区下限不能大于上限", "error")
                    return redirect(url_for("tiles_page"))
                try:
                    conn.execute(
                        "INSERT INTO tiles(code, group_name, glaze, low, high, layer, note)"
                        " VALUES (?,?,?,?,?,?,?)",
                        (
                            request.form["code"].strip(),
                            request.form["group_name"].strip(),
                            request.form["glaze"].strip(),
                            low, high,
                            request.form["layer"].strip(),
                            request.form.get("note", "").strip() or None,
                        ),
                    )
                    conn.commit()
                    flash("试片已添加", "ok")
                except Exception as exc:  # sqlite3.IntegrityError 等
                    flash(f"添加失败：{exc}", "error")
            elif action == "reset":
                db.reset_db()
                flash("已恢复演示数据并清空全部取出记录", "warn")
            return redirect(url_for("tiles_page"))

        tiles = db.load_tiles(conn)
        offsets = json.loads(db.get_setting(conn, "layer_offsets", "{}"))
        rows = []
        for t in tiles:
            r = tile_feasible_range(t, offsets)
            rows.append((t, r))
        return render_template("tiles.html", rows=rows, offsets=offsets)

    return app
