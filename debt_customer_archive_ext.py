# -*- coding: utf-8 -*-
"""Admin-only reversible customer removal, preserving every invoice and history.

Do not delete debt_customers, policy, WhatsApp or audit records. Active invoices
are moved to a frozen JSON snapshot when a customer is hidden. Restoring
inserts the identical invoices back with their original row IDs atomically.
"""
import hmac
import json
from flask import request, session, redirect, url_for, render_template, flash
from debt_customers_ext import ensure_customer_schema


def install_customer_archive(app, get_db, ensure_ledger, master_username):
    def manager():
        return bool(session.get('logged_in') and session.get('username') == master_username)

    def deny():
        if not session.get('logged_in'):
            return redirect(url_for('login'))
        return render_template('no_permission.html'), 403

    def token_valid():
        expected = session.get('_debt_delete_token') or ''
        supplied = request.form.get('debt_delete_token') or ''
        return bool(expected and hmac.compare_digest(expected, supplied))

    def setup():
        db = get_db()
        ensure_ledger(db)
        ensure_customer_schema(db)
        db.execute('''CREATE TABLE IF NOT EXISTS debt_customer_archives (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id INTEGER NOT NULL,
            customer_name TEXT NOT NULL,
            snapshot_json TEXT NOT NULL,
            invoice_count INTEGER NOT NULL DEFAULT 0,
            invoice_total REAL NOT NULL DEFAULT 0,
            remaining_total REAL NOT NULL DEFAULT 0,
            deleted_by TEXT NOT NULL,
            deleted_at TEXT NOT NULL DEFAULT (datetime('now')),
            restored_by TEXT,
            restored_at TEXT
        )''')
        db.execute('''CREATE UNIQUE INDEX IF NOT EXISTS idx_debt_customer_archive_active
            ON debt_customer_archives(customer_id) WHERE restored_at IS NULL''')
        db.commit()
        return db

    @app.route('/accounting/debts/customer/<int:customer_id>/archive', methods=['POST'])
    def debt_archive_customer(customer_id):
        if not manager():
            return deny()
        db = setup()
        if not token_valid() or request.form.get('confirm_delete') != f'DELETE_CUSTOMER:{customer_id}':
            return render_template('no_permission.html'), 403
        customer = db.execute('''SELECT * FROM debt_customers
            WHERE id=? AND merged_into_customer_id IS NULL''',(customer_id,)).fetchone()
        if customer is None:
            flash('ملف العميل غير موجود أو ليس الملف الرئيسي.', 'warning')
            return redirect(url_for('accounting_debts_branch',es='ALL'))
        existing = db.execute('''SELECT id FROM debt_customer_archives
            WHERE customer_id=? AND restored_at IS NULL''',(customer_id,)).fetchone()
        if existing:
            flash('تم نقل العميل إلى المحذوفات بالفعل.', 'warning')
            return redirect(url_for('accounting_debts_branch',es='ALL'))
        debts = db.execute('''SELECT * FROM debts_ledger WHERE customer_id=?
            ORDER BY invoice_date DESC,id DESC''',(customer_id,)).fetchall()
        snapshots = [dict(row) for row in debts]
        snapshot = json.dumps({'customer':dict(customer),'invoices':snapshots},ensure_ascii=False)
        invoice_total = round(sum(float(i['invoice_total'] or 0) for i in snapshots),2)
        remaining_total = round(sum(float(i['remaining_amount'] or 0) for i in snapshots),2)
        try:
            with db:
                db.execute('''INSERT INTO debt_customer_archives
                    (customer_id,customer_name,snapshot_json,invoice_count,
                     invoice_total,remaining_total,deleted_by)
                    VALUES (?,?,?,?,?,?,?)''',
                    (customer_id,customer['name'],snapshot,len(snapshots),
                     invoice_total,remaining_total,session['username']))
                removed = db.execute('DELETE FROM debts_ledger WHERE customer_id=?',(customer_id,)).rowcount
                if removed != len(snapshots):
                    raise ValueError('تغير عدد الفواتير أثناء الحذف. لم تُحذف أي بيانات.')
        except Exception:
            app.logger.exception('Customer archive failed for %s',customer_id)
            flash('تعذر أرشفة العميل. لم تُحذف البيانات؛ تحقق من صلاحية قاعدة البيانات.', 'danger')
            return redirect(url_for('accounting_debts_branch',es='ALL'))
        flash('تم نقل العميل وجميع فواتيره إلى محذوفات العملاء مع الاحتفاظ بسجل التواصل والسداد.','success')
        return redirect(url_for('accounting_debts_branch',es='ALL'))

    @app.route('/accounting/debts/customers-archive/<int:archive_id>/restore',methods=['POST'])
    def debt_restore_customer(archive_id):
        if not manager():
            return deny()
        db = setup()
        if not token_valid():
            return render_template('no_permission.html'), 403
        archive = db.execute('''SELECT * FROM debt_customer_archives
            WHERE id=? AND restored_at IS NULL''',(archive_id,)).fetchone()
        if not archive:
            flash('هذه النسخة غير موجودة أو تمت استعادتها.', 'warning')
            return redirect(url_for('accounting_debts_trash'))
        try:
            snapshot = json.loads(archive['snapshot_json'])
            original = snapshot['customer']
            invoices = snapshot['invoices']
            if (not isinstance(invoices,list) or int(original['id']) != int(archive['customer_id'])
                    or len(invoices) != archive['invoice_count']):
                raise ValueError('بيانات الأرشيف غير متطابقة.')
            current_customer = db.execute('SELECT * FROM debt_customers WHERE id=?',
                (archive['customer_id'],)).fetchone()
            if not current_customer or current_customer['merged_into_customer_id'] is not None:
                raise ValueError('العميل الأصلي لم يعد صالحًا للاستعادة.')
            if db.execute('SELECT 1 FROM debts_ledger WHERE customer_id=?',
                          (archive['customer_id'],)).fetchone():
                raise ValueError('يوجد بالفعل فواتير لهذا العميل؛ لا يمكن استعادة أرشيف فوق فواتير نشطة.')
            ids=[int(row['id']) for row in invoices]
            if len(ids)!=len(set(ids)) or any(int(row['customer_id'] or 0)!=int(archive['customer_id']) for row in invoices):
                raise ValueError('معرفات فواتير الأرشيف غير صحيحة.')
            for rowid in ids:
                if db.execute('SELECT 1 FROM debts_ledger WHERE id=?',(rowid,)).fetchone():
                    raise ValueError('رقم فاتورة داخلي مشغول بالفعل؛ لم تتم الاستعادة.')
            cols={r[1] for r in db.execute('PRAGMA table_info(debts_ledger)').fetchall()}
            required={'id','es','customer_id','invoice_total','paid_amount','remaining_amount'}
            for row in invoices:
                if not isinstance(row,dict) or not required.issubset(row):
                    raise ValueError('بيانات فاتورة ناقصة في الأرشيف.')
            with db:
                for row in invoices:
                    names=[name for name in row if name in cols]
                    if not required.issubset(names):
                        raise ValueError('الأعمدة المطلوبة للاستعادة غير متاحة.')
                    quoted=','.join('"'+name.replace('"','""')+'"' for name in names)
                    marks=','.join('?' for _ in names)
                    db.execute(f'INSERT INTO debts_ledger ({quoted}) VALUES ({marks})',
                               [row[name] for name in names])
                updated=db.execute('''UPDATE debt_customer_archives
                    SET restored_by=?,restored_at=datetime('now')
                    WHERE id=? AND restored_at IS NULL''',
                    (session['username'],archive_id)).rowcount
                if updated!=1:
                    raise ValueError('تمت استعادة هذه النسخة مسبقًا.')
        except (ValueError,KeyError,TypeError,OverflowError) as exc:
            flash(str(exc),'danger')
            return redirect(url_for('accounting_debts_trash'))
        except Exception:
            app.logger.exception('Customer restore failed for %s',archive_id)
            flash('تعذرت الاستعادة، ولم يتغير دفتر الديون.','danger')
            return redirect(url_for('accounting_debts_trash'))
        flash('تمت استعادة العميل وجميع فواتيره وأرقامها وتواريخها ومبالغها الأصلية.','success')
        return redirect(url_for('debt_customer_profile',customer_id=archive['customer_id']))

    return {'setup':setup}