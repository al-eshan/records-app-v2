# -*- coding: utf-8 -*-
"""Read-only source integration and audited completion tracking for automatic tasks.

Automatic task progress is stored separately; source records, employee dates,
and financial commitments are never modified by this module.
"""
import hashlib
from datetime import date, datetime, timedelta, timezone

from flask import flash, redirect, render_template, request, session, url_for


def _now():
    return datetime.now(timezone(timedelta(hours=3))).isoformat(timespec="seconds")


def _key(*parts):
    return hashlib.sha256("|".join(str(x or "") for x in parts).encode("utf-8")).hexdigest()


def ensure_auto_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS task_auto_status (
        auto_key TEXT PRIMARY KEY,
        status TEXT NOT NULL DEFAULT 'not_started',
        requested_by TEXT,
        approved_by TEXT,
        updated_at TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS task_auto_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        auto_key TEXT NOT NULL,
        action TEXT NOT NULL,
        actor TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_task_auto_history_key ON task_auto_history(auto_key,id DESC)")
    db.commit()


def build_auto_tasks(db, status_color, include_financial=False):
    """Build active alerts and optionally financial commitments with independent states.

    A renewed/edited source gets a new key, so approval for an old expiry
    cannot incorrectly mark the new alert complete.
    """
    ensure_auto_schema(db)
    today = date.today()
    alerts = []

    def add(source, name, number, expiry, key_parts):
        try:
            expiry_date = date.fromisoformat(str(expiry or "").strip())
        except (TypeError, ValueError, AttributeError):
            return
        days_left = (expiry_date - today).days
        if days_left > 45:
            return
        alerts.append({
            "source": source, "name": name, "number": number or "-",
            "expiry": expiry_date.isoformat(), "days_left": days_left,
            "color": status_color(expiry_date),
            "key": _key("alert", *key_parts, expiry_date.isoformat()),
            "kind": "alert",
        })

    for branch in ("ES1", "ES2", "ES3"):
        entries = db.execute(
            f"SELECT id,record_type,record_number,expiry_date FROM records_{branch.lower()}"
        ).fetchall()
        for item in entries:
            add(branch, item["record_type"] or "", item["record_number"],
                item["expiry_date"], (branch, item["id"]))

    employees = db.execute("""SELECT id,name_ar,passport_expiry,iqama_expiry,
                 insurance_expiry,contract_no,contract_expiry FROM employees""").fetchall()
    for emp in employees:
        name = (emp["name_ar"] or "").strip()
        for label, field in (("جواز", "passport_expiry"), ("إقامة", "iqama_expiry"),
                             ("تأمين", "insurance_expiry"), ("عقد", "contract_expiry")):
            add("الموظفين", f"انتهاء {label} {name}",
                emp["contract_no"] if field == "contract_expiry" else "-",
                emp[field], ("employee", emp["id"], field))
    alerts.sort(key=lambda item: (item["expiry"], item["name"]))

    financial = []
    if include_financial:
        commitments = db.execute("""SELECT id,party,amount,created_at,updated_at
            FROM financial_commitments ORDER BY id DESC""").fetchall()
        for item in commitments:
            financial.append({
                "id": item["id"], "party": item["party"],
                "amount": item["amount"], "created_at": item["created_at"],
                "key": _key("financial", item["id"], item["created_at"],
                            item["updated_at"], item["party"], item["amount"]),
                "kind": "financial",
            })

    all_items = alerts + financial
    keys = [item["key"] for item in all_items]
    saved = {}
    for start in range(0, len(keys), 400):
        batch = keys[start:start + 400]
        sql = "SELECT auto_key,status FROM task_auto_status WHERE auto_key IN (" + \
              ",".join("?" for _ in batch) + ")"
        for entry in db.execute(sql, batch).fetchall():
            saved[entry["auto_key"]] = entry["status"]

    for item in all_items:
        state = saved.get(item["key"], "not_started")
        if state not in ("not_started", "pending_review", "completed"):
            state = "not_started"
        item["status"] = state
        item["progress"] = 100 if state in ("pending_review", "completed") else 0

    return alerts, financial


def install_auto_actions(app, get_db, login_required, permission_required,
                         ensure_financial_commitments_schema,
                         ensure_employees_schema, status_color, token_valid):
    @app.route("/tasks/automatic/action", methods=["POST"])
    @login_required
    @permission_required("tasks")
    def task_auto_action():
        if not token_valid():
            return "رمز التحقق غير صالح. حدّث الصفحة وحاول مرة أخرى.", 400

        db = get_db()
        ensure_financial_commitments_schema(db)
        ensure_employees_schema(db)
        admin = session.get("username") == "adm-es"
        can_finance = bool((session.get("perms") or {}).get("financial_commitments"))
        alerts, financial = build_auto_tasks(db, status_color, include_financial=can_finance)
        auto_key = request.form.get("auto_key", "")
        chosen = next((item for item in alerts + financial if item["key"] == auto_key), None)
        if not chosen:
            return "المهمة التلقائية غير متاحة أو تغيّرت بياناتها، حدّث الصفحة.", 404
        action = request.form.get("action", "")
        state = chosen["status"]
        if action == "submit" and state == "not_started":
            new_state = "pending_review"
        elif action == "approve" and admin and state == "pending_review":
            new_state = "completed"
        elif action == "reopen" and admin and state in ("pending_review", "completed"):
            new_state = "not_started"
        else:
            return render_template("no_permission.html"), 403

        actor = session.get("username") or "unknown"
        now = _now()
        with db:
            db.execute("""INSERT INTO task_auto_status
              (auto_key,status,requested_by,approved_by,updated_at)
              VALUES (?,?,?,?,?)
              ON CONFLICT(auto_key) DO UPDATE SET
                  status=excluded.status,
                  requested_by=excluded.requested_by,
                  approved_by=excluded.approved_by,
                  updated_at=excluded.updated_at""",
              (auto_key, new_state, actor if action == "submit" else None,
               actor if action == "approve" else None, now))
            db.execute("""INSERT INTO task_auto_history
              (auto_key,action,actor,created_at) VALUES (?,?,?,?)""",
              (auto_key, action, actor, now))
        flash("تم تحديث حالة المهمة التلقائية ومؤشرات الإنجاز.", "success")
        return redirect(url_for("tasks") + "#tf-auto")
