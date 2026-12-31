# -*- coding: utf-8 -*-
"""Independent employee debt/payment notifications, NOT a financial ledger.

Legacy rows that were already applied remain untouched. New receipts never
change debts_ledger; management must enter invoices/payments manually.
"""
import hmac
import json
import math
import secrets
from datetime import date
from flask import request, session, render_template, redirect, url_for, flash, jsonify
from debt_customers_ext import ensure_customer_schema, normalized_phone, normalized_name

BRANCHES = ('ES1', 'ES2', 'ES3')


def install_debt_register(app, get_db, ensure_ledger, has_permission, master_username):
    def is_manager():
        return session.get('logged_in') and session.get('username') == master_username

    def can_view():
        return (session.get('logged_in') and session.get('account_scope') != 'maintenance'
                and (is_manager() or bool(has_permission('ALL'))))

    def permitted_branches():
        return list(BRANCHES) if is_manager() else [c for c in BRANCHES if has_permission(c)]

    def denied():
        if not session.get('logged_in'):
            return redirect(url_for('login'))
        return render_template('no_permission.html'), 403

    def token():
        if not session.get('_debt_register_csrf'):
            session['_debt_register_csrf'] = secrets.token_hex(24)
        return session['_debt_register_csrf']

    def valid_token():
        expected = session.get('_debt_register_csrf') or ''
        return bool(expected and hmac.compare_digest(expected, request.form.get('csrf_token') or ''))

    def ready():
        db = get_db()
        ensure_ledger(db)
        ensure_customer_schema(db)
        db.execute('''CREATE TABLE IF NOT EXISTS debt_register_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entry_type TEXT NOT NULL CHECK(entry_type IN ('debt','payment')),
            customer_name TEXT NOT NULL,
            mobile TEXT NOT NULL,
            branch_es TEXT NOT NULL,
            invoice_date TEXT NOT NULL,
            invoice_total REAL NOT NULL,
            amount REAL NOT NULL,
            target_debt_id INTEGER,
            applied_debt_id INTEGER,
            status TEXT NOT NULL DEFAULT 'pending',
            created_by TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            edited_by TEXT,
            edited_at TEXT,
            approved_by TEXT,
            approved_at TEXT
        )''')
        cols = {r[1] for r in db.execute('PRAGMA table_info(debt_register_entries)')}
        if 'invoice_no' not in cols:
            db.execute('ALTER TABLE debt_register_entries ADD COLUMN invoice_no TEXT')
        if 'customer_id' not in cols:
            db.execute('ALTER TABLE debt_register_entries ADD COLUMN customer_id INTEGER')
        db.execute('''CREATE TABLE IF NOT EXISTS debt_register_deleted (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_entry_id INTEGER NOT NULL,
            snapshot_json TEXT NOT NULL,
            deleted_by TEXT NOT NULL,
            deleted_at TEXT NOT NULL DEFAULT (datetime('now'))
        )''')
        db.execute('CREATE INDEX IF NOT EXISTS idx_debt_register_branch_status ON debt_register_entries(branch_es,status,id)')
        db.execute('CREATE INDEX IF NOT EXISTS idx_debt_register_customer_id ON debt_register_entries(customer_id,id)')
        db.commit()
        return db

    def amount_value(raw):
        try:
            number = float(str(raw or '').replace(',', ''))
            if not math.isfinite(number) or number <= 0 or number > 999999999.99:
                raise ValueError()
            rounded = round(number, 2)
            if rounded <= 0:
                raise ValueError()
            return rounded
        except (ValueError, TypeError):
            raise ValueError('أدخل مبلغًا صحيحًا أكبر من صفر.')

    def form_data(form, allowed, db):
        kind = (form.get('entry_type') or '').strip()
        if kind not in ('debt', 'payment'):
            raise ValueError('اختر نوع العملية.')
        branch = (form.get('branch_es') or '').strip().upper()
        if branch not in allowed:
            raise ValueError('غير مصرح لك بالتسجيل في هذا الفرع.')
        name = (form.get('customer_name') or '').strip()[:150]
        mobile = (form.get('mobile') or '').strip()[:40]
        linked_raw = (form.get('customer_id') or '').strip()
        customer_id = None
        if linked_raw:
            try:
                customer_id = int(linked_raw)
            except (TypeError, ValueError):
                raise ValueError('ملف العميل المختار غير صحيح. أعد اختيار العميل.')
            selected = db.execute('''SELECT c.id,c.name,c.mobile FROM debt_customers c
                WHERE c.id=? AND c.merged_into_customer_id IS NULL
                AND NOT EXISTS (SELECT 1 FROM debt_customer_archives archived
                  WHERE archived.customer_id=c.id AND archived.restored_at IS NULL)''',
                (customer_id,)).fetchone()
            if not selected:
                raise ValueError('ملف العميل المختار غير موجود أو محذوف. ابحث عنه مجددًا.')
            # Canonical identity is owned by management. A notification form
            # must not change the customer's official name or phone.
            name = selected['name']
            mobile = selected['mobile'] or ''
        if len(name) < 2:
            raise ValueError('اسم العميل مطلوب.')
        if mobile and not normalized_phone(mobile):
            raise ValueError('رقم الجوال غير صالح؛ اتركه فارغًا إذا كان غير متوفر.')
        invoice_no = (form.get('invoice_no') or '').strip()[:80]
        if not invoice_no:
            raise ValueError('رقم الفاتورة مطلوب لتتمكن من طباعتها ومراجعتها.')
        amount = amount_value(form.get('amount'))
        return dict(entry_type=kind, branch_es=branch, customer_name=name,
                    mobile=mobile, customer_id=customer_id, invoice_no=invoice_no,
                    amount=amount, invoice_date=date.today().isoformat(),
                    invoice_total=amount, target_debt_id=None)

    @app.route('/accounting/debts/register/customer-search', methods=['GET'])
    def debt_registration_customer_search():
        if not can_view():
            return denied()
        db=ready()
        q=(request.args.get('q') or '').strip()[:100]
        if len(q)<2:
            return jsonify({'customers':[]})
        n=normalized_name(q)
        trans=q.translate(str.maketrans('٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹','01234567890123456789'))
        digits=''.join(ch for ch in trans if '0'<=ch<='9')
        # LIKE wildcard characters are escaped to prevent unwanted wide results.
        def sql_like(v):
            return v.replace('!','!!').replace('%','!%').replace('_','!_')
        filters=[]
        params=[]
        if n:
            filters.append("c.normalized_name LIKE ? ESCAPE '!'")
            params.append('%'+sql_like(n)+'%')
        if len(digits)>=2:
            filters.append("c.normalized_phone LIKE ? ESCAPE '!'")
            params.append('%'+sql_like(digits)+'%')
            # Search the 9665... canonical format when a user types 05...
            if digits.startswith('05'):
                filters.append("c.normalized_phone LIKE ? ESCAPE '!'")
                params.append('%966'+sql_like(digits[1:])+'%')
            elif digits.startswith('5'):
                filters.append("c.normalized_phone LIKE ? ESCAPE '!'")
                params.append('%966'+sql_like(digits)+'%')
            filters.append('c.id=?')
            params.append(int(digits))
        if not filters:
            return jsonify({'customers':[]})
        results=db.execute("""SELECT c.id,c.name,c.mobile FROM debt_customers c
            WHERE c.merged_into_customer_id IS NULL
             AND NOT EXISTS (SELECT 1 FROM debt_customer_archives a
                 WHERE a.customer_id=c.id AND a.restored_at IS NULL)
             AND (""" + ' OR '.join(filters) + """)
            ORDER BY c.id DESC LIMIT 30""",params).fetchall()
        return jsonify({'customers':[{'id':int(c['id']),'name':c['name'],
            'mobile':c['mobile'] or ''} for c in results]})

    @app.route('/accounting/debts/register', methods=['GET', 'POST'])
    def debt_registration():
        if not can_view():
            return denied()
        db = ready()
        allowed = permitted_branches()
        csrf = token()
        if request.method == 'POST':
            if not valid_token():
                return render_template('no_permission.html'), 403
            action = (request.form.get('action') or '').strip()
            try:
                entry_id = int(request.form.get('entry_id') or 0)
            except (ValueError, TypeError):
                entry_id = 0
            if action == 'add' or action == 'edit':
                if action == 'edit' and not is_manager():
                    return denied()
                try:
                    data = form_data(request.form, allowed, db)
                    if action == 'add':
                        with db:
                            db.execute('''INSERT INTO debt_register_entries
                                (entry_type,customer_name,mobile,branch_es,invoice_no,
                                 invoice_date,invoice_total,amount,target_debt_id,created_by,customer_id)
                                VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
                                (data['entry_type'],data['customer_name'],data['mobile'],
                                 data['branch_es'],data['invoice_no'],data['invoice_date'],
                                 data['invoice_total'],data['amount'],None,session['username'],
                                 data['customer_id']))
                        flash('تم تسجيل البلاغ. لم يُضف أي دين أو سداد إلى حساب العميل.', 'success')
                    else:
                        row = db.execute('SELECT * FROM debt_register_entries WHERE id=?', (entry_id,)).fetchone()
                        if not row:
                            raise ValueError('البلاغ غير موجود.')
                        with db:
                            db.execute('''UPDATE debt_register_entries SET entry_type=?,customer_name=?,mobile=?,
                                branch_es=?,invoice_no=?,amount=?,invoice_total=?,customer_id=?,
                                edited_by=?,edited_at=datetime('now') WHERE id=?''',
                                (data['entry_type'],data['customer_name'],data['mobile'],
                                 data['branch_es'],data['invoice_no'],data['amount'],data['invoice_total'],
                                 data['customer_id'],session['username'],entry_id))
                        flash('تم تعديل البلاغ فقط، دون تغيير أرصدة العملاء.', 'success')
                except ValueError as exc:
                    flash(str(exc),'danger')
                return redirect(url_for('debt_registration'))
            if action in ('approve', 'delete'):
                if not is_manager():
                    return denied()
                row = db.execute('SELECT * FROM debt_register_entries WHERE id=?', (entry_id,)).fetchone()
                if not row:
                    flash('البلاغ غير موجود أو سبق حذفه.', 'warning')
                    return redirect(url_for('debt_registration'))
                if action == 'delete':
                    # Archive even approved entries. Any legacy applied debt is
                    # intentionally untouched, as are all current ledger rows.
                    with db:
                        db.execute('''INSERT INTO debt_register_deleted
                            (source_entry_id,snapshot_json,deleted_by) VALUES (?,?,?)''',
                            (entry_id,json.dumps(dict(row),ensure_ascii=False),session['username']))
                        db.execute('DELETE FROM debt_register_entries WHERE id=?',(entry_id,))
                    flash('حُذف البلاغ وأُرشف؛ لم يتغير دفتر الديون.', 'success')
                elif row['status'] == 'approved':
                    flash('سبق اعتماد استلام هذا البلاغ.', 'warning')
                else:
                    # Receipt approval is ONLY acknowledgement, not a posting.
                    with db:
                        db.execute('''UPDATE debt_register_entries
                            SET status='approved',approved_by=?,approved_at=datetime('now')
                            WHERE id=? AND status='pending' ''',(session['username'],entry_id))
                    flash('تم اعتماد استلام البلاغ فقط. أضف الفاتورة أو السداد يدويًا من ملف العميل.', 'success')
                return redirect(url_for('debt_registration'))
            return render_template('no_permission.html'), 403

        selected = (request.args.get('branch') or 'ALL').upper()
        if selected not in ('ALL',)+BRANCHES:
            selected = 'ALL'
        if selected == 'ALL':
            rows = db.execute('SELECT * FROM debt_register_entries ORDER BY id DESC LIMIT 2000').fetchall()
        else:
            rows = db.execute('SELECT * FROM debt_register_entries WHERE branch_es=? ORDER BY id DESC LIMIT 2000', (selected,)).fetchall()
        edit_row = None
        if request.args.get('edit_id'):
            if not is_manager():
                return denied()
            try:
                eid = int(request.args['edit_id'])
            except (TypeError,ValueError):
                eid = 0
            edit_row = db.execute('SELECT * FROM debt_register_entries WHERE id=?',(eid,)).fetchone()
        return render_template('debt_register.html',entries=rows,branches=allowed,
            edit_row=edit_row,is_manager=is_manager(),view_branches=BRANCHES,
            csrf_token=csrf,selected_branch=selected,
            entry_type=request.args.get('type','debt'))

    @app.route('/accounting/debts/register/receipt/<int:entry_id>', methods=['GET'])
    def debt_registration_receipt(entry_id):
        if not can_view():
            return denied()
        db = ready()
        row = db.execute('SELECT * FROM debt_register_entries WHERE id=?',(entry_id,)).fetchone()
        if not row:
            return render_template('no_permission.html'), 404
        return render_template('debt_register_receipt.html',row=row)

    return {'setup':ready}