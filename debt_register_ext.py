# -*- coding: utf-8 -*-
"""Debt registration and management receipt approval (separate from collections).

Entries are staged in debt_register_entries and affect debts_ledger only upon
single, explicit manager approval. Existing ledger records are untouched.
"""
import hmac
import math
import secrets
from datetime import date
from flask import request, session, render_template, redirect, url_for, flash
from debt_customers_ext import ensure_customer_schema, normalized_name, normalized_phone, customer_matches, create_customer

BRANCHES = ('ES1', 'ES2', 'ES3')


def install_debt_register(app, get_db, ensure_ledger, has_permission, master_username):
    def authorized(branch='ALL'):
        if not session.get('logged_in') or session.get('account_scope') == 'maintenance':
            return False
        if session.get('username') == master_username:
            return True
        return bool(has_permission(branch))

    def is_manager():
        return session.get('username') == master_username

    def access_denied():
        if not session.get('logged_in'):
            return redirect(url_for('login'))
        return render_template('no_permission.html'), 403

    def allowed_branches():
        return [branch for branch in BRANCHES if authorized(branch)]

    def csrf_token():
        if not session.get('_debt_register_csrf'):
            session['_debt_register_csrf'] = secrets.token_hex(24)
        return session['_debt_register_csrf']

    def verified_csrf():
        expected = session.get('_debt_register_csrf') or ''
        submitted = request.form.get('csrf_token') or ''
        return bool(expected and hmac.compare_digest(expected, submitted))

    def ready():
        db = get_db()
        ensure_ledger(db)
        ensure_customer_schema(db)
        db.execute('''CREATE TABLE IF NOT EXISTS debt_register_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entry_type TEXT NOT NULL CHECK(entry_type IN ('debt','payment')),
            customer_name TEXT NOT NULL,
            mobile TEXT NOT NULL,
            branch_es TEXT NOT NULL CHECK(branch_es IN ('ES1','ES2','ES3')),
            invoice_date TEXT NOT NULL,
            invoice_total REAL NOT NULL CHECK(invoice_total > 0),
            amount REAL NOT NULL CHECK(amount > 0),
            target_debt_id INTEGER,
            applied_debt_id INTEGER,
            status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','processing','approved')),
            created_by TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            edited_by TEXT,
            edited_at TEXT,
            approved_by TEXT,
            approved_at TEXT
        )''')
        db.execute('''CREATE INDEX IF NOT EXISTS idx_debt_register_branch_status
                      ON debt_register_entries(branch_es,status,id)''')
        db.execute('''CREATE INDEX IF NOT EXISTS idx_debt_register_target
                      ON debt_register_entries(target_debt_id)''')
        db.commit()
        return db

    def parse_positive(raw):
        try:
            value = float(str(raw or '').replace(',', '').strip())
            if not math.isfinite(value) or value <= 0 or value > 999999999.99:
                return None
            return round(value, 2) if round(value, 2) > 0 else None
        except (ValueError, TypeError):
            return None

    def is_valid_date(raw):
        try:
            date.fromisoformat(raw)
            return True
        except (TypeError, ValueError):
            return False

    def target_invoice(db, target_id, branch):
        return db.execute('''SELECT * FROM debts_ledger
            WHERE id=? AND es=? AND remaining_amount>0''', (target_id, branch)).fetchone()

    def form_record(db, form, allowed):
        entry_type = (form.get('entry_type') or '').strip()
        branch = (form.get('branch_es') or '').strip().upper()
        if branch not in allowed:
            raise ValueError('الفرع غير مسموح لك.')
        if entry_type not in ('debt','payment'):
            raise ValueError('اختر نوع العملية.')
        amount = parse_positive(form.get('amount'))
        if amount is None:
            raise ValueError('أدخل مبلغًا صحيحًا أكبر من صفر.')
        if entry_type == 'payment':
            try:
                debt_id = int(form.get('target_debt_id') or 0)
            except (ValueError, TypeError):
                debt_id = 0
            target = target_invoice(db, debt_id, branch)
            if not target:
                raise ValueError('اختر فاتورة دين قائمة لها مبلغ متبقٍ في الفرع المحدد.')
            if amount > round(float(target['remaining_amount'] or 0), 2):
                raise ValueError('مبلغ السداد يتجاوز الرصيد المتبقي في الفاتورة.')
            return dict(entry_type='payment', branch_es=branch,
                invoice_date=date.today().isoformat(),
                customer_name=target['customer_name'], mobile=target['mobile'] or '',
                invoice_total=round(float(target['invoice_total'] or 0),2),
                amount=amount, target_debt_id=debt_id)

        name = (form.get('customer_name') or '').strip()[:150]
        mobile = (form.get('mobile') or '').strip()[:40]
        invoice_date = (form.get('invoice_date') or date.today().isoformat()).strip()
        invoice_total = parse_positive(form.get('invoice_total'))
        if len(name) < 2:
            raise ValueError('اسم العميل مطلوب.')
        if not normalized_phone(mobile):
            raise ValueError('رقم الجوال غير صالح؛ أدخل رقمًا صحيحًا مع رمز الدولة عند الحاجة.')
        if not is_valid_date(invoice_date):
            raise ValueError('تاريخ الفاتورة غير صحيح.')
        if invoice_total is None or amount > invoice_total:
            raise ValueError('مبلغ الدين يجب أن يكون أكبر من صفر ولا يتجاوز مبلغ الفاتورة.')
        return dict(entry_type='debt', branch_es=branch, invoice_date=invoice_date,
            customer_name=name, mobile=mobile, invoice_total=invoice_total,
            amount=amount, target_debt_id=None)

    def approve(db, entry):
        """Executed in a transaction after exclusively claiming the pending row."""
        if entry['entry_type'] == 'payment':
            target = target_invoice(db, entry['target_debt_id'], entry['branch_es'])
            if target is None:
                raise ValueError('الفاتورة الأصلية لم تعد متاحة للسداد.')
            if float(entry['amount']) > float(target['remaining_amount']) + 0.004:
                raise ValueError('المبلغ المتبقي تغير، وأصبح أقل من مبلغ السداد. عدّل العملية قبل اعتمادها.')
            paid = round(float(target['paid_amount'] or 0) + float(entry['amount']), 2)
            remaining = round(float(target['invoice_total']) - paid, 2)
            if remaining < -0.004:
                raise ValueError('السداد يتجاوز إجمالي الدين.')
            db.execute('''UPDATE debts_ledger SET paid_amount=?,remaining_amount=?,
                updated_at=datetime('now') WHERE id=? AND es=?''',
                (paid, max(0.0,remaining),target['id'],target['es']))
            return int(target['id'])

        # Do not accidentally link two different people into one customer file.
        matches = customer_matches(db,entry['customer_name'],entry['mobile'],limit=25)
        norm_phone = normalized_phone(entry['mobile'])
        norm_name = normalized_name(entry['customer_name'])
        confirmed = []
        for obj in matches:
            c = obj['customer']
            same_phone = bool(norm_phone and c['normalized_phone'] == norm_phone)
            same_name = c['normalized_name'] == norm_name
            if same_phone and same_name:
                confirmed.append(c)
            elif same_phone or (same_name and c['normalized_phone']):
                raise ValueError('يوجد ملف عميل باسم أو رقم جوال متعارض. راجع بيانات العميل في متابعة الدين قبل الاعتماد.')
        if len(confirmed) > 1:
            raise ValueError('يوجد أكثر من ملف مطابق. راجع دمج ملفات العميل أولًا قبل الاعتماد.')
        duplicates = db.execute('''SELECT id FROM debts_ledger
            WHERE es=? AND invoice_date=? AND ABS(invoice_total-?)<0.005
              AND (mobile=? OR customer_name=?) LIMIT 1''',
            (entry['branch_es'],entry['invoice_date'],entry['invoice_total'],
             entry['mobile'],entry['customer_name'])).fetchone()
        if duplicates:
            raise ValueError('توجد فاتورة مطابقة في دفتر الديون. راجع السجل منعًا لتكرار الدين.')
        if confirmed:
            customer_id = int(confirmed[0]['id'])
        else:
            # Weak name similarities are not auto-merged, preserving customer identity.
            customer_id = create_customer(db,entry['customer_name'],entry['mobile'],'')
        paid = round(float(entry['invoice_total']) - float(entry['amount']),2)
        cursor = db.execute('''INSERT INTO debts_ledger
            (es,invoice_no,invoice_date,customer_name,mobile,address,
             invoice_total,paid_amount,remaining_amount,customer_id)
             VALUES (?,'',?,?,?,'',?,?,?,?)''',
            (entry['branch_es'],entry['invoice_date'],entry['customer_name'],
             entry['mobile'],entry['invoice_total'],paid,entry['amount'],customer_id))
        return int(cursor.lastrowid)

    @app.route('/accounting/debts/register', methods=['GET','POST'])
    def debt_registration():
        if not authorized('ALL'):
            return access_denied()
        db = ready()
        branches = allowed_branches()
        csrf_token()
        redirect_here = lambda: redirect(url_for('debt_registration'))
        if request.method == 'POST':
            if not verified_csrf():
                return render_template('no_permission.html'), 403
            action = (request.form.get('action') or '').strip()
            try:
                entry_id = int(request.form.get('entry_id') or 0)
            except (TypeError, ValueError):
                entry_id = 0
            if action in ('add','edit'):
                # Employees can only submit new requests. Only the master
                # administrator may revise a pending amount, branch or client.
                if action == 'edit' and not is_manager():
                    return access_denied()
                try:
                    data = form_record(db,request.form,branches)
                    if action == 'edit':
                        original = db.execute('SELECT * FROM debt_register_entries WHERE id=?',(entry_id,)).fetchone()
                        if not original or original['status'] != 'pending':
                            raise ValueError('لا يمكن تعديل عملية معتمدة أو غير موجودة.')
                        if not authorized(original['branch_es']):
                            return access_denied()
                        if not is_manager():
                            return access_denied()
                        with db:
                            count = db.execute('''UPDATE debt_register_entries SET
                              entry_type=?,customer_name=?,mobile=?,branch_es=?,invoice_date=?,
                              invoice_total=?,amount=?,target_debt_id=?,edited_by=?,edited_at=datetime('now')
                              WHERE id=? AND status='pending' ''',
                              (data['entry_type'],data['customer_name'],data['mobile'],
                               data['branch_es'],data['invoice_date'],data['invoice_total'],
                               data['amount'],data['target_debt_id'],session.get('username'),entry_id)).rowcount
                            if count != 1:
                                raise ValueError('تغيرت حالة العملية؛ أعد تحميل الصفحة.')
                        flash('تم تعديل العملية قبل اعتماد الإدارة.', 'success')
                    else:
                        with db:
                            db.execute('''INSERT INTO debt_register_entries
                              (entry_type,customer_name,mobile,branch_es,invoice_date,
                               invoice_total,amount,target_debt_id,created_by)
                               VALUES (?,?,?,?,?,?,?,?,?)''',
                              (data['entry_type'],data['customer_name'],data['mobile'],
                               data['branch_es'],data['invoice_date'],data['invoice_total'],
                               data['amount'],data['target_debt_id'],session.get('username')))
                        flash('تم حفظ العملية بانتظار اعتماد استلام الإدارة. لن تؤثر في الرصيد حتى الاعتماد.', 'success')
                except ValueError as exc:
                    flash(str(exc), 'danger')
                return redirect_here()
            if action in ('approve','delete'):
                if not is_manager():
                    return access_denied()
                entry = db.execute('SELECT * FROM debt_register_entries WHERE id=?',(entry_id,)).fetchone()
                if not entry or entry['status'] != 'pending':
                    flash('هذه العملية غير موجودة أو سبق اعتمادها.', 'warning')
                    return redirect_here()
                if action == 'delete':
                    with db:
                        db.execute('DELETE FROM debt_register_entries WHERE id=? AND status=?',
                                   (entry_id,'pending'))
                    flash('حُذفت العملية المعلقة دون تغيير دفتر الديون.', 'success')
                    return redirect_here()
                try:
                    # UPDATE with status guard serializes concurrent approvals and
                    # ensures exactly one posting to debts_ledger.
                    with db:
                        claimed = db.execute('''UPDATE debt_register_entries SET status='processing'
                            WHERE id=? AND status='pending' ''',(entry_id,)).rowcount
                        if claimed != 1:
                            raise ValueError('تمت معالجة العملية بالفعل.')
                        applied_id = approve(db,entry)
                        db.execute('''UPDATE debt_register_entries
                            SET status='approved',applied_debt_id=?,approved_by=?,
                                approved_at=datetime('now') WHERE id=? AND status='processing' ''',
                            (applied_id,session.get('username'),entry_id))
                    flash('تم اعتماد استلام الإدارة وترحيل العملية إلى متابعة الدين.', 'success')
                except ValueError as exc:
                    flash(str(exc), 'danger')
                return redirect_here()
            flash('الإجراء غير معروف.', 'danger')
            return redirect_here()

        # Every debt-enabled employee can inspect the pending records of all
        # three branches, but may submit new records only in assigned branches.
        selected_branch = (request.args.get('branch') or 'ALL').upper()
        if selected_branch not in ('ALL',)+BRANCHES:
            selected_branch = 'ALL'
        edit_row = None
        try:
            edit_id = int(request.args.get('edit_id') or 0)
        except (ValueError,TypeError):
            edit_id = 0
        if edit_id:
            if not is_manager():
                return access_denied()
            edit_row = db.execute('SELECT * FROM debt_register_entries WHERE id=? AND status=?',
                                   (edit_id,'pending')).fetchone()
            if edit_row and (edit_row['branch_es'] not in branches or not is_manager()):
                return access_denied()
        if selected_branch == 'ALL':
            entries = db.execute('SELECT * FROM debt_register_entries ORDER BY id DESC LIMIT 500').fetchall()
        else:
            entries = db.execute('''SELECT * FROM debt_register_entries
                WHERE branch_es=? ORDER BY id DESC LIMIT 500''',(selected_branch,)).fetchall()
        invoices = db.execute('''SELECT id,es,customer_name,mobile,invoice_total,remaining_amount
             FROM debts_ledger WHERE remaining_amount>0 ORDER BY id DESC LIMIT 2000''').fetchall()
        invoices = [r for r in invoices if r['es'] in branches]
        return render_template('debt_register.html',entries=entries,branches=branches,
            invoices=invoices,edit_row=edit_row,is_manager=is_manager(),
            selected_branch=selected_branch,view_branches=BRANCHES,
            csrf_token=csrf_token(),
            entry_type=(request.args.get('type') if request.args.get('type') in ('debt','payment') else 'debt'),
            today=date.today().isoformat())

    @app.route('/accounting/debts/register/receipt/<int:entry_id>', methods=['GET'])
    def debt_registration_receipt(entry_id):
        # Always use the register screen; approval needs POST plus session token.
        return redirect(url_for('debt_registration',edit_id=entry_id))

    return {"setup": ready}
