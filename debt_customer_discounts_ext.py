# -*- coding: utf-8 -*-
"""Independent, auditable customer-level discounts (never modify invoice lines)."""
import hmac
import math
import secrets
import sqlite3
from flask import session, request, redirect, url_for, render_template, flash


TABLE = 'debt_customer_discount_journal'


def ensure_discount_schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS debt_customer_discount_journal (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        customer_id INTEGER NOT NULL,
        action TEXT NOT NULL CHECK(action IN ('discount','reversal')),
        amount REAL NOT NULL CHECK(amount > 0),
        old_discount REAL NOT NULL,
        new_discount REAL NOT NULL,
        old_due REAL NOT NULL,
        new_due REAL NOT NULL,
        note TEXT NOT NULL DEFAULT '',
        performed_by TEXT NOT NULL,
        request_id TEXT NOT NULL UNIQUE,
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
    )''')
    db.execute('''CREATE INDEX IF NOT EXISTS idx_customer_discount_journal_customer
        ON debt_customer_discount_journal(customer_id,id)''')
    db.commit()


def customer_discounts(db):
    """Net discount per customer; independent of invoice values and payments."""
    # Callers create schema first. SUM handles historical zero-customer cases.
    rows = db.execute('''SELECT customer_id,
        ROUND(SUM(CASE WHEN action='discount' THEN amount ELSE -amount END),2) AS amount
        FROM debt_customer_discount_journal GROUP BY customer_id''').fetchall()
    return {int(row['customer_id']): round(float(row['amount'] or 0),2) for row in rows}


def customer_discount(db, customer_id):
    row = db.execute('''SELECT ROUND(COALESCE(SUM(CASE
            WHEN action='discount' THEN amount ELSE -amount END),0),2)
            AS amount FROM debt_customer_discount_journal WHERE customer_id=?''',
            (customer_id,)).fetchone()
    return round(float(row['amount'] or 0),2)


def customer_gross_remaining(db, customer_id):
    row = db.execute('''SELECT ROUND(COALESCE(SUM(remaining_amount),0),2) AS amount
        FROM debts_ledger WHERE customer_id=?''', (customer_id,)).fetchone()
    return round(float(row['amount'] or 0),2)


def customer_net_remaining(db, customer_id):
    return round(max(0.0, customer_gross_remaining(db, customer_id) - customer_discount(db, customer_id)),2)


def check_discount_capacity(db, customer_id, new_gross):
    """Keep customer credit <= gross after any payment, invoice edit or deletion."""
    if round(new_gross,2) + 0.005 < customer_discount(db, customer_id):
        raise ValueError('العملية ستجعل خصومات العميل أعلى من إجمالي المتبقي. ألغِ جزءًا من الخصم أولًا.')


def install_customer_discounts(app, get_db, ensure_ledger, master_username):
    def admin():
        return bool(session.get('logged_in') and session.get('username') == master_username)

    def deny():
        if not session.get('logged_in'):
            return redirect(url_for('login'))
        return render_template('no_permission.html'), 403

    @app.route('/accounting/debts/customer/<int:customer_id>/discount', methods=['POST'])
    def debt_admin_customer_discount(customer_id):
        if not admin():
            return deny()
        token = session.get('_debt_admin_csrf') or ''
        supplied = request.form.get('csrf_token') or ''
        if not token or not hmac.compare_digest(token, supplied):
            return render_template('no_permission.html'),403
        try:
            action = (request.form.get('operation') or '').strip()
            if action not in ('discount', 'reversal'):
                raise ValueError('نوع عملية الخصم غير صحيح.')
            amount = round(float((request.form.get('amount') or '').replace(',','')),2)
            if not math.isfinite(amount) or not (0 < amount <= 999999999.99):
                raise ValueError('أدخل مبلغًا موجبًا صحيحًا.')
            request_id = (request.form.get('request_id') or '').strip()
            if len(request_id) != 32 or any(x not in '0123456789abcdef' for x in request_id):
                raise ValueError('انتهت صلاحية نموذج الخصم، حدّث الصفحة.')
            note = (request.form.get('note') or '').strip()[:300]
            db = get_db()
            ensure_ledger(db)
            from debt_customers_ext import ensure_customer_schema
            ensure_customer_schema(db)
            ensure_discount_schema(db)
            # SQLite serialized writer lock prevents simultaneous approved adjustments.
            db.execute('BEGIN IMMEDIATE')
            try:
                customer = db.execute('''SELECT id FROM debt_customers WHERE id=?
                      AND merged_into_customer_id IS NULL''',(customer_id,)).fetchone()
                archived = db.execute('''SELECT id FROM debt_customer_archives
                      WHERE customer_id=? AND restored_at IS NULL''',(customer_id,)).fetchone()
                if not customer or archived:
                    raise ValueError('ملف العميل غير نشط أو موجود في المحذوفات.')
                existing = db.execute('SELECT id FROM debt_customer_discount_journal WHERE request_id=?',
                    (request_id,)).fetchone()
                if existing:
                    raise ValueError('تم تسجيل هذه العملية سابقًا؛ لم يتكرر الخصم.')
                old_discount = customer_discount(db, customer_id)
                gross = customer_gross_remaining(db, customer_id)
                new_discount = round(old_discount + (amount if action == 'discount' else -amount),2)
                if new_discount < -0.005:
                    raise ValueError('قيمة إلغاء الخصم تتجاوز الخصومات المسجلة للعميل.')
                if new_discount > gross + 0.005:
                    raise ValueError('لا يمكن خصم مبلغ أكبر من إجمالي مديونية العميل المتبقية.')
                old_due = round(gross - old_discount,2)
                new_due = round(gross - new_discount,2)
                db.execute('''INSERT INTO debt_customer_discount_journal
                    (customer_id,action,amount,old_discount,new_discount,old_due,
                     new_due,note,performed_by,request_id)
                     VALUES (?,?,?,?,?,?,?,?,?,?)''',
                    (customer_id,action,amount,old_discount,new_discount,old_due,
                     new_due,note,session['username'],request_id))
                db.commit()
            except Exception:
                db.rollback()
                raise
            flash('تم تسجيل خصم على إجمالي العميل دون تغيير أي فاتورة.' if action == 'discount'
                  else 'تم تصحيح الخصم على إجمالي العميل دون تغيير الفواتير.', 'success')
        except (ValueError, TypeError, sqlite3.IntegrityError) as exc:
            flash(str(exc) if not isinstance(exc, sqlite3.IntegrityError)
                  else 'تم تسجيل هذه العملية مسبقًا أو حدث تعارض؛ لم يُكرر الخصم.', 'danger')
        return redirect(url_for('debt_customer_profile',customer_id=customer_id))

    return {'setup':ensure_discount_schema}