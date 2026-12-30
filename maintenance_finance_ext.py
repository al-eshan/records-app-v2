# -*- coding: utf-8 -*-
"""MAINT-only financial controls. Never changes ES1/ES2/ES3 accounts.

Cash entrusted to the owner is an internal custody transfer, NOT revenue.
Legacy daily_line_items.cash_received entries are read-only historical owner
withdrawals for reconciliation, not automatically added to current owner vault.
"""
from datetime import date
from decimal import Decimal, InvalidOperation
import hmac
import secrets
from flask import flash, redirect, render_template, request, session, url_for

CATEGORIES = ('cash_sales', 'mada', 'bank_transfers', 'tamara', 'emkan',
              'credit_sales', 'cash_returns', 'inputs', 'petty', 'debt',
              'payment', 'cash_received', 'debt_collection_cash',
              'cash_in', 'supplier_refund_cash')
OUTFLOW_TYPES = {'bank_deposit': 'إيداع في حساب المنشأة',
                 'return_workshop': 'إرجاع النقد لصندوق الورشة',
                 'owner_draw': 'مسحوبات شخصية للمالك',
                 'other': 'صرف آخر موثق من الخزينة'}
COST_TYPES = {'parts_used': 'تكلفة قطع غيار مستهلكة',
              'labor': 'أجور فنيين مباشرة',
              'rent': 'إيجار الورشة',
              'utilities': 'كهرباء ومياه واتصالات',
              'other_cost': 'مصاريف تشغيلية أخرى',
              'payment_fees': 'عمولات الدفع الإلكتروني'}


def cents(raw):
    try:
        v = Decimal(str(raw or '').replace(',', ''))
        if not v.is_finite() or v <= 0 or v > Decimal('99999999.99') or v != v.quantize(Decimal('0.01')):
            raise InvalidOperation()
        return int(v * 100)
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError('أدخل مبلغًا موجبًا بحد أقصى منزلتين عشريتين.')


def as_date(raw):
    try:
        return date.fromisoformat(str(raw or '')).isoformat()
    except (TypeError, ValueError):
        raise ValueError('التاريخ غير صحيح.')


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS maint_owner_handover (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        day_date TEXT NOT NULL,
        amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
        status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
        note TEXT NOT NULL DEFAULT '',
        requested_by TEXT NOT NULL,
        requested_at TEXT NOT NULL DEFAULT (datetime('now')),
        reviewed_by TEXT,
        reviewed_at TEXT,
        review_note TEXT,
        request_key TEXT NOT NULL UNIQUE
    )''')
    db.execute('CREATE INDEX IF NOT EXISTS idx_maint_handover_date ON maint_owner_handover(day_date,status)')
    db.execute('''CREATE TABLE IF NOT EXISTS maint_owner_outflow (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        day_date TEXT NOT NULL,
        amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
        kind TEXT NOT NULL CHECK(kind IN ('bank_deposit','return_workshop','owner_draw','other')),
        note TEXT NOT NULL DEFAULT '',
        created_by TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        request_key TEXT NOT NULL UNIQUE
    )''')
    db.execute('CREATE INDEX IF NOT EXISTS idx_maint_owner_outflow_date ON maint_owner_outflow(day_date)')
    db.execute('''CREATE TABLE IF NOT EXISTS maint_period_costs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        day_date TEXT NOT NULL,
        category TEXT NOT NULL CHECK(category IN
            ('parts_used','labor','rent','utilities','other_cost','payment_fees')),
        amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
        note TEXT NOT NULL DEFAULT '',
        created_by TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        request_key TEXT NOT NULL UNIQUE
    )''')
    db.execute('CREATE INDEX IF NOT EXISTS idx_maint_cost_date ON maint_period_costs(day_date,category)')
    db.commit()
    return db


def _transfer_sums(db, start, end):
    approved = db.execute('''SELECT day_date,SUM(amount_cents) AS v FROM maint_owner_handover
        WHERE status='approved' AND day_date BETWEEN ? AND ? GROUP BY day_date''', (start,end)).fetchall()
    handover = {r['day_date']: int(r['v'] or 0)/100 for r in approved}
    outflow_rows = db.execute('''SELECT day_date,kind,SUM(amount_cents) AS v FROM maint_owner_outflow
        WHERE day_date BETWEEN ? AND ? GROUP BY day_date,kind''', (start,end)).fetchall()
    outflows = {}
    for r in outflow_rows:
        outflows.setdefault(r['day_date'],{})[r['kind']] = int(r['v'] or 0)/100
    return handover, outflows


def period_summary(db, start, end):
    """Accumulate recorded workshop transactions; do not invent old invoices.

    Totals are operational indications, not audited net profit or VAT return.
    Cash changes are controlled independently of payment-channel sales.
    """
    setup(db)
    rows = db.execute('''SELECT id,day_date,cash_start,cash_end,ledger_version,cash_received,
                      mada,bank_transfers FROM daily_header
                      WHERE es='MAINT' AND day_date BETWEEN ? AND ? ORDER BY day_date''',
                      (start,end)).fetchall()
    handover, outflows = _transfer_sums(db,start,end)
    res = {'sales':0.0, 'sales_returns':0.0, 'sales_net':0.0,
           'cash_sales':0.0,'credit_sales':0.0,'old_debt':0.0,
           'legacy_owner_withdrawals':0.0,'approved_owner_withdrawals':0.0,
           'cash_collections':0.0,'cash_purchases':0.0,'cash_expenses':0.0,
           'expected_cash_diff':0.0,'cash_diff_days':0,'legacy_days':0,
           'registered_costs':0.0,'days':len(rows),'reported_days':0,
           'bank_deposit':0.0,'return_workshop':0.0,'owner_draw':0.0,'other':0.0,
           'period_from':start,'period_to':end,'daily':[]}
    for h in rows:
        d=h['day_date']; old=(int(h['ledger_version'] or 1)!=2)
        sums={k:0.0 for k in CATEGORIES}
        if old:
            res['legacy_days']+=1
            # No documented method for reconstructing sales from old cash-drawer changes.
            legacy=float(h['cash_received'] or 0)
            sums['cash_received']=legacy
        else:
            q=db.execute('''SELECT category,COALESCE(SUM(amount),0) AS v
                FROM daily_line_items WHERE header_id=? GROUP BY category''',(h['id'],)).fetchall()
            for r in q:
                if r['category'] in sums:
                    sums[r['category']]=float(r['v'] or 0)
            res['reported_days']+=1
        applied=handover.get(d,0.0)
        outs=outflows.get(d,{})
        for k in OUTFLOW_TYPES:
            res[k]+=outs.get(k,0.0)
        res['legacy_owner_withdrawals']+=sums['cash_received']
        res['approved_owner_withdrawals']+=applied
        if old:
            res['daily'].append({'date':d,'legacy':True,'sales':None,'expected':None,'variance':None,
                                 'owner_handover':applied+sums['cash_received']})
            continue
        # Sales by method plus separately recorded credit sales. The old
        # ambiguous 'debt' category is NEVER silently reclassified as revenue.
        sales=sum(sums[k] for k in ('cash_sales','mada','bank_transfers',
                                    'tamara','emkan','credit_sales'))
        net=sales-sums['cash_returns']
        cash_sales=sums['cash_sales']
        # Purchases+petty reduce cash only when paid from the workshop drawer.
        # If paid elsewhere, record those costs in the separate expense ledger.
        expected=(float(h['cash_start'] or 0)+cash_sales+sums['debt_collection_cash']
                  +sums['cash_in']+sums['supplier_refund_cash']
                  -sums['inputs']-sums['petty']-sums['cash_returns']
                  -sums['cash_received']-applied+outs.get('return_workshop',0.0))
        difference=float(h['cash_end'] or 0)-expected
        res['sales']+=sales;res['sales_returns']+=sums['cash_returns'];res['sales_net']+=net
        res['cash_sales']+=cash_sales;res['credit_sales']+=sums['credit_sales']
        res['old_debt']+=sums['debt']
        res['cash_collections']+=sums['debt_collection_cash']
        res['cash_purchases']+=sums['inputs'];res['cash_expenses']+=sums['petty']
        res['expected_cash_diff']+=difference;res['cash_diff_days']+=1
        res['daily'].append({'date':d,'legacy':False,'sales':sales,'net_sales':net,
                             'expected':expected,'actual':float(h['cash_end'] or 0),
                             'variance':difference,
                             'owner_handover':applied+sums['cash_received']})
    # Daily/cumulative owner transfers are independent of daily_header rows.
    res['approved_owner_withdrawals']=sum(handover.values())
    cost_rows=db.execute('''SELECT category, SUM(amount_cents) AS v
        FROM maint_period_costs WHERE day_date BETWEEN ? AND ? GROUP BY category''',(start,end)).fetchall()
    res['costs']={k:0.0 for k in COST_TYPES}
    for r in cost_rows:
        if r['category'] in res['costs']:
            res['costs'][r['category']]=int(r['v'] or 0)/100
    res['registered_costs']=sum(res['costs'].values())
    # This is only an operational margin on tax-inclusive sales; it is NOT net profit.
    res['operational_margin_indicator']=res['sales_net']-res['registered_costs']
    res['owner_handover_all']=res['approved_owner_withdrawals']+res['legacy_owner_withdrawals']
    return res


def install_maintenance_finance(app, get_db, ensure_daily_schema, permitted, owner_username):
    def permitted_or_denied():
        if not session.get('logged_in'):
            return redirect(url_for('login'))
        if not permitted():
            return render_template('no_permission.html'),403
        return None

    def is_owner():
        return session.get('logged_in') and session.get('username')==owner_username

    def token():
        if not session.get('_maint_finance_csrf'):
            session['_maint_finance_csrf']=secrets.token_urlsafe(32)
        return session['_maint_finance_csrf']

    def valid_token():
        return hmac.compare_digest(session.get('_maint_finance_csrf',''),
                                   request.form.get('csrf_token','')) and bool(session.get('_maint_finance_csrf'))

    @app.route('/maintenance/cash-custody',methods=['GET','POST'])
    def maintenance_cash_custody():
        denial=permitted_or_denied()
        if denial is not None:return denial
        db=setup(get_db());token()
        if request.method=='POST':
            if not valid_token():return render_template('no_permission.html'),403
            action=request.form.get('action','')
            try:
                if action=='request':
                    dt=as_date(request.form.get('day_date'))
                    amount=cents(request.form.get('amount'))
                    note=(request.form.get('note') or '').strip()[:300]
                    with db:
                        changed=db.execute('''INSERT OR IGNORE INTO maint_owner_handover
                          (day_date,amount_cents,note,requested_by,request_key)
                          VALUES (?,?,?,?,?)''',(dt,amount,note,session.get('username'),request.form.get('request_key') or secrets.token_hex(24)))
                    flash('تم تسجيل تسليم النقدية بانتظار اعتماد المالك. لا تُخصم من الصندوق حتى الاعتماد.' if changed.rowcount else 'الطلب مسجل مسبقًا ولم يتكرر.', 'success' if changed.rowcount else 'info')
                elif action in ('approve','reject'):
                    if not is_owner():return render_template('no_permission.html'),403
                    row_id=int(request.form.get('id','0'))
                    state='approved' if action=='approve' else 'rejected'
                    note=(request.form.get('review_note') or '').strip()[:300]
                    with db:
                        changed=db.execute('''UPDATE maint_owner_handover
                          SET status=?,reviewed_by=?,reviewed_at=datetime('now'),review_note=?
                          WHERE id=? AND status='pending' ''',
                          (state,session.get('username'),note,row_id)).rowcount
                    flash('تم اعتماد الاستلام.' if changed and state=='approved' else
                          'تم رفض الطلب.' if changed else 'الطلب غير موجود أو عولج مسبقًا.',
                          'success' if changed else 'warning')
                elif action=='outflow':
                    if not is_owner():return render_template('no_permission.html'),403
                    kind=request.form.get('kind','')
                    if kind not in OUTFLOW_TYPES:raise ValueError('نوع الحركة غير صحيح.')
                    dt=as_date(request.form.get('day_date'))
                    amount=cents(request.form.get('amount'))
                    note=(request.form.get('note') or '').strip()[:300]
                    with db:
                        available=db.execute("SELECT COALESCE(SUM(amount_cents),0) FROM maint_owner_handover WHERE status='approved'").fetchone()[0]
                        spent=db.execute('SELECT COALESCE(SUM(amount_cents),0) FROM maint_owner_outflow').fetchone()[0]
                        if int(available or 0)-int(spent or 0)<amount:
                            raise ValueError('المبلغ يتجاوز الرصيد الموثق لدى المالك. السحوبات القديمة غير الموثقة لا تُضاف تلقائيًا.')
                        changed=db.execute('''INSERT OR IGNORE INTO maint_owner_outflow
                            (day_date,amount_cents,kind,note,created_by,request_key)
                            VALUES (?,?,?,?,?,?)''',(dt,amount,kind,note,session['username'],request.form.get('request_key') or secrets.token_hex(24)))
                    flash('تم تسجيل حركة الخزينة دون التأثير على إيرادات الصيانة.' if changed.rowcount else 'تم تجاهل تكرار نفس العملية.', 'success' if changed.rowcount else 'info')
                elif action=='cost':
                    if not is_owner():return render_template('no_permission.html'),403
                    kind=request.form.get('kind','')
                    if kind not in COST_TYPES:raise ValueError('نوع التكلفة غير صحيح.')
                    dt=as_date(request.form.get('day_date'))
                    amount=cents(request.form.get('amount'))
                    note=(request.form.get('note') or '').strip()[:300]
                    with db:
                        changed=db.execute('''INSERT OR IGNORE INTO maint_period_costs
                            (day_date,amount_cents,category,note,created_by,request_key)
                            VALUES (?,?,?,?,?,?)''',(dt,amount,kind,note,session['username'],request.form.get('request_key') or secrets.token_hex(24)))
                    flash('تم تسجيل التكلفة للفترة المحاسبية. لا تسجل المصروف مرتين في دفتر التكاليف.' if changed.rowcount else 'تم تجاهل تكرار نفس العملية.', 'success' if changed.rowcount else 'info')
                else:
                    return render_template('no_permission.html'),403
            except (ValueError, TypeError) as exc:
                flash(str(exc),'danger')
            return redirect(url_for('maintenance_cash_custody'))
        incoming=db.execute('''SELECT * FROM maint_owner_handover ORDER BY id DESC LIMIT 150''').fetchall()
        outflow=db.execute('''SELECT * FROM maint_owner_outflow ORDER BY id DESC LIMIT 100''').fetchall()
        costs=db.execute('''SELECT * FROM maint_period_costs ORDER BY id DESC LIMIT 100''').fetchall()
        approved=db.execute("SELECT COALESCE(SUM(amount_cents),0) FROM maint_owner_handover WHERE status='approved'").fetchone()[0]
        out_total=db.execute('SELECT COALESCE(SUM(amount_cents),0) FROM maint_owner_outflow').fetchone()[0]
        return render_template('maintenance_cash_custody.html',today=date.today().isoformat(),
          csrf_token=token(),incoming=incoming,outflow=outflow,costs=costs,
          owner_balance=(int(approved or 0)-int(out_total or 0))/100,
          owner_total=int(approved or 0)/100,owner=is_owner(),
          outflow_types=OUTFLOW_TYPES,cost_types=COST_TYPES,request_key=secrets.token_hex(24))

    @app.route('/maintenance/financial-summary',methods=['GET'])
    def maintenance_financial_summary():
        denial=permitted_or_denied()
        if denial is not None:return denial
        db=get_db();ensure_daily_schema(db)
        now=date.today();period=(request.args.get('period') or 'month').strip()
        if period not in ('day','month','year','custom'):
            period='month'
        if period=='day':
            start=end=now.isoformat()
        elif period=='year':
            start=f'{now.year}-01-01';end=f'{now.year}-12-31'
        elif period=='custom':
            try:
                start=as_date(request.args.get('from'));end=as_date(request.args.get('to'))
                if start>end:raise ValueError('فترة التقرير غير صحيحة.')
            except ValueError:
                start=f'{now.year}-{now.month:02d}-01';end=now.isoformat()
        else:
            start=f'{now.year}-{now.month:02d}-01';end=now.isoformat()
        summary=period_summary(db,start,end)
        return render_template('maintenance_financial_summary.html',period=period,
          summary=summary,from_date=start,to_date=end,cost_types=COST_TYPES,
          owner=is_owner())

    return {'setup':setup,'summary':period_summary}