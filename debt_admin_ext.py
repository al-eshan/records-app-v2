# -*- coding: utf-8 -*-
"""Central manual debt invoice management; no employee notification auto-posts.

All historical debts_ledger rows survive as individual invoices. Newly
created invoices have es='ADM' and belong to a single customer_id. Invoice
amount adjustments are journaled. Deletions keep an immutable snapshot.
"""
import hmac
import json
import math
import secrets
from datetime import date
from flask import session, request, redirect, url_for, render_template, flash
from debt_customers_ext import ensure_customer_schema, normalized_name, normalized_phone, customer_matches, create_customer
from debt_customer_discounts_ext import (ensure_discount_schema, customer_discount,
    customer_gross_remaining, check_discount_capacity)


def install_debt_admin(app, get_db, ensure_ledger, master_username):
    def admin():
        return bool(session.get('logged_in') and session.get('username') == master_username)

    def deny():
        if not session.get('logged_in'):
            return redirect(url_for('login'))
        return render_template('no_permission.html'), 403

    def csrf():
        if not session.get('_debt_admin_csrf'):
            session['_debt_admin_csrf'] = secrets.token_hex(24)
        return session['_debt_admin_csrf']

    def checked():
        a = session.get('_debt_admin_csrf') or ''
        b = request.form.get('csrf_token') or ''
        return bool(a and hmac.compare_digest(a,b))

    def ready():
        db = get_db()
        ensure_ledger(db)
        ensure_customer_schema(db)
        ensure_discount_schema(db)
        db.execute('''CREATE TABLE IF NOT EXISTS debt_invoice_adjustments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            debt_id INTEGER NOT NULL,
            customer_id INTEGER NOT NULL,
            action TEXT NOT NULL CHECK(action IN ('increase','decrease')),
            amount REAL NOT NULL,
            old_total REAL NOT NULL,
            new_total REAL NOT NULL,
            old_remaining REAL NOT NULL,
            new_remaining REAL NOT NULL,
            note TEXT,
            performed_by TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        )''')
        db.execute('CREATE INDEX IF NOT EXISTS idx_invoice_adjustments_customer ON debt_invoice_adjustments(customer_id,id)')
        db.execute('''CREATE TABLE IF NOT EXISTS debt_invoice_payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            debt_id INTEGER NOT NULL,
            customer_id INTEGER NOT NULL,
            action TEXT NOT NULL CHECK(action IN ('payment','reversal')),
            amount REAL NOT NULL,
            old_paid REAL NOT NULL,
            new_paid REAL NOT NULL,
            old_remaining REAL NOT NULL,
            new_remaining REAL NOT NULL,
            note TEXT,
            performed_by TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        )''')
        db.execute('CREATE INDEX IF NOT EXISTS idx_invoice_payments_customer ON debt_invoice_payments(customer_id,id)')
        db.execute('''CREATE TABLE IF NOT EXISTS debt_admin_invoice_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            debt_id INTEGER NOT NULL,
            action TEXT NOT NULL,
            before_json TEXT,
            after_json TEXT,
            performed_by TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        )''')
        db.commit()
        return db

    def positive(raw):
        try:
            n = round(float(str(raw or '').replace(',','')),2)
            if not math.isfinite(n) or not (0 < n <= 999999999.99):
                raise ValueError()
            return n
        except (ValueError,TypeError):
            raise ValueError('المبلغ يجب أن يكون رقمًا موجبًا صحيحًا.')

    def date_value(raw):
        try:
            value = date.fromisoformat(raw)
            return value.isoformat()
        except (ValueError,TypeError):
            raise ValueError('تاريخ الفاتورة غير صحيح.')

    def customer(db, customer_id):
        c = db.execute('SELECT * FROM debt_customers WHERE id=? AND merged_into_customer_id IS NULL',(customer_id,)).fetchone()
        if c is None:
            raise ValueError('ملف العميل غير موجود أو لم يعد نشطًا.')
        if db.execute('''SELECT 1 FROM debt_customer_archives
                WHERE customer_id=? AND restored_at IS NULL''',(customer_id,)).fetchone():
            raise ValueError('العميل موجود في المحذوفات. استعد ملفه أولًا قبل تسجيل فواتير أو سداد.')
        return c

    def invoice(db, customer_id, invoice_id):
        row=db.execute('SELECT * FROM debts_ledger WHERE id=? AND customer_id=?',
                       (invoice_id,customer_id)).fetchone()
        if not row:
            raise ValueError('الفاتورة غير موجودة داخل ملف هذا العميل.')
        return row

    def destination(customer_id):
        return redirect(url_for('debt_customer_profile',customer_id=customer_id))

    def write_audit(db, row_id, action, before=None, after=None):
        db.execute('''INSERT INTO debt_admin_invoice_audit
            (debt_id,action,before_json,after_json,performed_by)
            VALUES (?,?,?,?,?)''',(row_id,action,
            json.dumps(dict(before),ensure_ascii=False) if before is not None else None,
            json.dumps(dict(after),ensure_ascii=False) if after is not None else None,
            session.get('username') or ''))

    @app.route('/accounting/debts/customer/<int:customer_id>/edit',methods=['POST'])
    def debt_admin_edit_customer(customer_id):
        """Management-only customer identity correction, across every invoice."""
        if not admin():
            return deny()
        if not checked():
            flash('انتهت صلاحية طلب التعديل. افتح ملف العميل وحاول مجددًا.', 'danger')
            return destination(customer_id)
        db=ready()
        try:
            current=customer(db,customer_id)
            name=(request.form.get('name') or '').strip()
            mobile=(request.form.get('mobile') or '').strip()
            if not (2 <= len(name) <= 150) or not normalized_name(name):
                raise ValueError('اسم العميل مطلوب ويجب أن يكون من حرفين إلى 150 حرفًا.')
            if len(mobile)>40 or (mobile and not normalized_phone(mobile)):
                raise ValueError('رقم الجوال غير صحيح. يمكنك تركه فارغًا إذا كان غير متوفر.')
            old_name=current['name'] or ''
            old_mobile=current['mobile'] or ''
            if name==old_name and mobile==old_mobile:
                flash('لم تتغير بيانات العميل.', 'info')
                return destination(customer_id)
            old_normalized=normalized_phone(old_mobile)
            new_normalized=normalized_phone(mobile)
            with db:
                db.execute('''UPDATE debt_customers SET name=?,normalized_name=?,
                    mobile=?,normalized_phone=?,updated_at=datetime('now')
                    WHERE id=? AND merged_into_customer_id IS NULL''',
                    (name,normalized_name(name),mobile,new_normalized,customer_id))
                # Older invoices contain denormalized snapshots. Keep them in
                # sync so legacy searches, exports and collection flows do not
                # silently use a stale customer name or phone number.
                db.execute('''UPDATE debts_ledger
                    SET customer_name=?,mobile=? WHERE customer_id=?''',
                    (name,mobile,customer_id))
                if old_normalized!=new_normalized:
                    # Consent from the old phone number must not transfer to
                    # a different recipient; reapproval is needed to message.
                    db.execute('''UPDATE debt_customer_policy
                        SET policy='pending',consent_at=NULL,consent_source=NULL,
                            pause_until=NULL,updated_by=?,updated_at=datetime('now')
                        WHERE customer_id=?''',
                        (session.get('username') or '',customer_id))
                    # Pending confirmation links for WhatsApp chats opened
                    # against the old number must not be confirmed as new.
                    cols={col[1] for col in db.execute(
                        'PRAGMA table_info(debt_manual_whatsapp_open)').fetchall()}
                    if {'status','cancelled_at','cancelled_by'}.issubset(cols):
                        db.execute('''UPDATE debt_manual_whatsapp_open
                            SET status='cancelled',cancelled_at=datetime('now'),
                                cancelled_by=?
                            WHERE customer_id=? AND status='opened' ''',
                            (session.get('username') or '',customer_id))
                db.execute('''INSERT INTO debt_customer_identity_audit
                    (customer_id,old_name,new_name,old_mobile,new_mobile,performed_by)
                    VALUES (?,?,?,?,?,?)''',
                    (customer_id,old_name,name,old_mobile,mobile,
                     session.get('username') or ''))
            flash('تم تعديل اسم العميل وجواله في جميع فواتيره دون تغيير أي مبلغ أو سداد.' +
                  (' تم إلغاء موافقة المراسلة القديمة؛ يلزم توثيق الموافقة للجوال الجديد.'
                   if old_normalized!=new_normalized else ''),'success')
        except ValueError as ex:
            flash(str(ex),'danger')
        return destination(customer_id)

    @app.route('/accounting/debts/management/customer',methods=['GET','POST'])
    def debt_admin_new_customer():
        if not admin():
            return deny()
        db = ready()
        csrf()
        if request.method == 'POST':
            if not checked():
                return render_template('no_permission.html'),403
            name=(request.form.get('name') or '').strip()[:150]
            mobile=(request.form.get('mobile') or '').strip()[:40]
            if len(name)<2 or (mobile and not normalized_phone(mobile)):
                flash('أدخل اسم العميل. الجوال اختياري، لكن يجب أن يكون صحيحًا عند إدخاله.', 'danger')
                return redirect(url_for('debt_admin_new_customer'))
            matches=customer_matches(db,name,mobile,limit=100)
            if matches:
                flash('يوجد ملف مشابه. راجع ملفات العملاء الحالية قبل إنشاء ملف جديد لمنع تكرار العميل.', 'danger')
                return redirect(url_for('debt_admin_new_customer'))
            archived_match=(db.execute('''SELECT c.id FROM debt_customers c
                JOIN debt_customer_archives a ON a.customer_id=c.id
                WHERE a.restored_at IS NULL AND c.normalized_phone=?
                LIMIT 1''',(normalized_phone(mobile),)).fetchone() if mobile else None)
            if archived_match:
                flash('هذا الجوال مرتبط بعميل موجود في محذوفات العملاء. استعد ملفه أولًا لمنع تكرار الحساب.', 'danger')
                return redirect(url_for('debt_admin_new_customer'))
            with db:
                cid=create_customer(db,name,mobile,'')
            flash('تم إنشاء ملف العميل بالإدارة دون تسجيل مديونية.', 'success')
            return destination(cid)
        return render_template('debt_admin_new_customer.html',csrf_token=csrf())

    @app.route('/accounting/debts/customer/<int:customer_id>/invoice',methods=['POST'])
    def debt_admin_add_invoice(customer_id):
        if not admin():
            return deny()
        db=ready()
        if not checked():
            return render_template('no_permission.html'),403
        try:
            c=customer(db,customer_id)
            number=(request.form.get('invoice_no') or '').strip()[:80]
            if not number:
                raise ValueError('رقم الفاتورة مطلوب.')
            invoice_date=date_value((request.form.get('invoice_date') or '').strip())
            amount=positive(request.form.get('amount'))
            duplicate=db.execute('''SELECT id FROM debts_ledger WHERE customer_id=?
                    AND invoice_no=?''',(customer_id,number)).fetchone()
            if duplicate:
                raise ValueError('رقم الفاتورة مسجل مسبقًا لهذا العميل. افتح الفاتورة الحالية بدل تكرارها.')
            with db:
                cur=db.execute('''INSERT INTO debts_ledger
                    (es,invoice_no,invoice_date,customer_name,mobile,address,
                     invoice_total,paid_amount,remaining_amount,customer_id)
                     VALUES ('ADM',?,?,?,?,?, ?,0,?,?)''',
                     (number,invoice_date,c['name'],c['mobile'] or '',c['address'] or '',
                      amount,amount,customer_id))
                write_audit(db,cur.lastrowid,'create',None,{
                    'invoice_no':number,'invoice_date':invoice_date,'amount':amount,
                    'customer_id':customer_id})
            flash('تمت إضافة الفاتورة إلى ملف العميل يدويًا.','success')
        except ValueError as ex:
            flash(str(ex),'danger')
        return destination(customer_id)

    @app.route('/accounting/debts/customer/<int:customer_id>/invoice/<int:invoice_id>/edit',methods=['POST'])
    def debt_admin_edit_invoice(customer_id,invoice_id):
        if not admin():
            return deny()
        db=ready()
        if not checked():
            return render_template('no_permission.html'),403
        try:
            customer(db,customer_id)
            old=invoice(db,customer_id,invoice_id)
            number=(request.form.get('invoice_no') or '').strip()[:80]
            new_date=date_value((request.form.get('invoice_date') or '').strip())
            if not number:
                raise ValueError('رقم الفاتورة مطلوب.')
            other=db.execute('''SELECT id FROM debts_ledger WHERE customer_id=?
                AND invoice_no=? AND id<>?''',(customer_id,number,invoice_id)).fetchone()
            if other:
                raise ValueError('رقم الفاتورة مستخدم بالفعل في ملف هذا العميل.')
            with db:
                db.execute('''UPDATE debts_ledger SET invoice_no=?,invoice_date=?,
                    updated_at=datetime('now') WHERE id=? AND customer_id=?''',
                    (number,new_date,invoice_id,customer_id))
                write_audit(db,invoice_id,'edit_invoice_metadata',old,{
                    'invoice_no':number,'invoice_date':new_date})
            flash('تم تعديل بيانات الفاتورة دون تغيير مبلغها.', 'success')
        except ValueError as ex:
            flash(str(ex),'danger')
        return destination(customer_id)

    @app.route('/accounting/debts/customer/<int:customer_id>/invoice/<int:invoice_id>/adjust',methods=['POST'])
    def debt_admin_adjust_invoice(customer_id,invoice_id):
        if not admin():
            return deny()
        db=ready()
        if not checked():
            return render_template('no_permission.html'),403
        try:
            customer(db,customer_id)
            old=invoice(db,customer_id,invoice_id)
            action=(request.form.get('operation') or '').strip()
            if action != 'increase':
                raise ValueError('الخصم أصبح على إجمالي حساب العميل، وليس على فاتورة. استخدم قسم خصم إجمالي العميل بالأعلى.')
            value=positive(request.form.get('amount'))
            delta=value if action=='increase' else -value
            old_total=round(float(old['invoice_total'] or 0),2)
            old_remaining=round(float(old['remaining_amount'] or 0),2)
            total=round(old_total+delta,2)
            remaining=round(old_remaining+delta,2)
            if total < 0 or remaining < 0:
                raise ValueError('لا يمكن خصم مبلغ يتجاوز المستحق المتبقي أو المسدد سابقًا.')
            note=(request.form.get('note') or '').strip()[:300]
            with db:
                db.execute('''UPDATE debts_ledger SET invoice_total=?,remaining_amount=?,
                    updated_at=datetime('now') WHERE id=? AND customer_id=?''',
                    (total,remaining,invoice_id,customer_id))
                db.execute('''INSERT INTO debt_invoice_adjustments
                    (debt_id,customer_id,action,amount,old_total,new_total,
                     old_remaining,new_remaining,note,performed_by)
                    VALUES (?,?,?,?,?,?,?,?,?,?)''',
                    (invoice_id,customer_id,action,value,old_total,total,
                     old_remaining,remaining,note,session['username']))
            flash('تم تحديث مبلغ الفاتورة مع تسجيل العملية في سجل التعديلات.', 'success')
        except ValueError as ex:
            flash(str(ex),'danger')
        return destination(customer_id)

    @app.route('/accounting/debts/customer/<int:customer_id>/invoice/<int:invoice_id>/payment',methods=['POST'])
    def debt_admin_payment(customer_id,invoice_id):
        if not admin():
            return deny()
        db=ready()
        if not checked():
            return render_template('no_permission.html'),403
        try:
            customer(db,customer_id)
            old=invoice(db,customer_id,invoice_id)
            action=(request.form.get('operation') or '').strip()
            if action not in ('payment','reversal'):
                raise ValueError('نوع السداد غير صالح.')
            value=positive(request.form.get('amount'))
            old_paid=round(float(old['paid_amount'] or 0),2)
            old_rem=round(float(old['remaining_amount'] or 0),2)
            signed=value if action=='payment' else -value
            new_paid=round(old_paid+signed,2)
            new_rem=round(old_rem-signed,2)
            if new_paid < 0 or new_rem < 0:
                raise ValueError('مبلغ السداد يتجاوز المتبقي، أو قيمة تصحيح السداد تتجاوز المسدد سابقًا.')
            check_discount_capacity(db, customer_id,
                customer_gross_remaining(db,customer_id) - old_rem + new_rem)
            note=(request.form.get('note') or '').strip()[:300]
            with db:
                db.execute('''UPDATE debts_ledger SET paid_amount=?,remaining_amount=?,
                    updated_at=datetime('now') WHERE id=? AND customer_id=?''',
                    (new_paid,new_rem,invoice_id,customer_id))
                db.execute('''INSERT INTO debt_invoice_payments
                    (debt_id,customer_id,action,amount,old_paid,new_paid,
                     old_remaining,new_remaining,note,performed_by)
                    VALUES (?,?,?,?,?,?,?,?,?,?)''',
                    (invoice_id,customer_id,action,value,old_paid,new_paid,
                     old_rem,new_rem,note,session['username']))
            flash('تم تحديث السداد المسجل مع الحفاظ على قيمة الفاتورة الأصلية.', 'success')
        except ValueError as ex:
            flash(str(ex),'danger')
        return destination(customer_id)

    @app.route('/accounting/debts/customer/<int:customer_id>/invoice/<int:invoice_id>/delete',methods=['POST'])
    def debt_admin_delete_invoice(customer_id,invoice_id):
        if not admin():
            return deny()
        db=ready()
        if not checked():
            return render_template('no_permission.html'),403
        try:
            customer(db,customer_id)
            old=invoice(db,customer_id,invoice_id)
            if request.form.get('confirm_delete') != f'DELETE:{invoice_id}':
                raise ValueError('تأكيد الحذف غير صحيح.')
            check_discount_capacity(db, customer_id,
                customer_gross_remaining(db,customer_id) - float(old['remaining_amount'] or 0))
            # Retain legacy WhatsApp and followup data as independent history;
            # snapshot deleted invoice in existing restore-capable archive.
            db.execute('''CREATE TABLE IF NOT EXISTS debt_deleted_archive (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                debt_id INTEGER NOT NULL,
                branch_es TEXT NOT NULL,
                customer_id INTEGER,
                snapshot_json TEXT NOT NULL,
                deleted_by TEXT NOT NULL,
                deleted_at TEXT NOT NULL DEFAULT (datetime('now')),
                restored_by TEXT,
                restored_at TEXT
            )''')
            with db:
                db.execute('''INSERT INTO debt_deleted_archive
                    (debt_id,branch_es,customer_id,snapshot_json,deleted_by)
                    VALUES (?,?,?,?,?)''',
                    (invoice_id,old['es'],customer_id,
                     json.dumps(dict(old),ensure_ascii=False),session['username']))
                write_audit(db,invoice_id,'delete',old,None)
                deleted=db.execute('DELETE FROM debts_ledger WHERE id=? AND customer_id=?',
                                   (invoice_id,customer_id)).rowcount
                if deleted!=1:
                    raise ValueError('تغيرت بيانات الفاتورة، ولم ينفذ الحذف.')
            flash('نُقلت الفاتورة إلى محذوفات الديون، ويمكن استعادتها.', 'success')
        except ValueError as ex:
            flash(str(ex),'danger')
        return destination(customer_id)

    return {'setup':ready, 'csrf':csrf}