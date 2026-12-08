# -*- coding: utf-8 -*-
"""Al Eshan task board extension: additive SQLite migrations, real assignees and audit trail.

Only manual tasks are managed here. Financial-commitment task links remain untouched.
"""
from datetime import date, datetime, timedelta, timezone
import hmac
import uuid

from flask import request, session, flash, redirect, url_for, render_template

PRIORITIES = ('critical', 'high', 'medium', 'low')
STATUSES = ('not_started', 'in_progress', 'blocked', 'pending_review', 'completed')
BRANCHES = ('ES1', 'ES2', 'ES3', 'ADMIN')


def setup_task_schema(db):
    """Idempotent additive schema migration. Does not remove or rewrite old rows."""
    db.execute('''CREATE TABLE IF NOT EXISTS tasks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        due_date TEXT,
        created_at TEXT
    )''')
    columns = {row[1] for row in db.execute('PRAGMA table_info(tasks)').fetchall()}
    additions = {
        'description': 'TEXT',
        'priority': "TEXT NOT NULL DEFAULT 'medium'",
        'status': "TEXT NOT NULL DEFAULT 'not_started'",
        'progress': 'INTEGER NOT NULL DEFAULT 0',
        'progress_mode': "TEXT NOT NULL DEFAULT 'manual'",
        'assigned_user_id': 'INTEGER',
        'branch_es': 'TEXT',
        'start_date': 'TEXT',
        'created_by': 'TEXT',
        'updated_at': 'TEXT',
        'completed_at': 'TEXT',
        'is_archived': 'INTEGER NOT NULL DEFAULT 0',
        'is_deleted': 'INTEGER NOT NULL DEFAULT 0',
        'deleted_at': 'TEXT',
        'deleted_by': 'TEXT',
    }
    for field, kind in additions.items():
        if field not in columns:
            db.execute(f'ALTER TABLE tasks ADD COLUMN {field} {kind}')
    db.execute('''CREATE TABLE IF NOT EXISTS task_steps (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id INTEGER NOT NULL,
        title TEXT NOT NULL,
        is_done INTEGER NOT NULL DEFAULT 0,
        completed_at TEXT,
        completed_by TEXT,
        sort_order INTEGER NOT NULL DEFAULT 0
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS task_activity (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id INTEGER NOT NULL,
        actor TEXT NOT NULL,
        action TEXT NOT NULL,
        note TEXT,
        before_progress INTEGER,
        after_progress INTEGER,
        created_at TEXT NOT NULL
    )''')
    db.execute('CREATE INDEX IF NOT EXISTS idx_task_steps_task ON task_steps(task_id,sort_order,id)')
    db.execute('CREATE INDEX IF NOT EXISTS idx_task_activity_task ON task_activity(task_id,id DESC)')
    db.execute('CREATE INDEX IF NOT EXISTS idx_tasks_assigned ON tasks(assigned_user_id,is_archived)')
    db.commit()


def _now():
    return datetime.now(timezone(timedelta(hours=3))).isoformat(timespec='seconds')


def _csrf():
    if not session.get('_tasks_csrf'):
        session['_tasks_csrf'] = uuid.uuid4().hex
    return session['_tasks_csrf']


def _token_valid():
    expected = session.get('_tasks_csrf') or ''
    received = request.form.get('tasks_csrf') or ''
    return bool(expected and received and hmac.compare_digest(expected, received))


def _log(db, task_id, action, note='', before=None, after=None):
    db.execute('''INSERT INTO task_activity
        (task_id, actor, action, note, before_progress, after_progress, created_at)
        VALUES (?,?,?,?,?,?,?)''',
        (task_id, session.get('username') or 'unknown', action, (note or '')[:2000], before, after, _now()))


def _date(value):
    value = (value or '').strip()
    if not value:
        return None
    return date.fromisoformat(value).isoformat()


def _int_progress(value):
    n = int(value)
    if not 0 <= n <= 100:
        raise ValueError('progress out of range')
    return n


def _manual_task(db, tid, include_archived=False, include_deleted=False):
    return db.execute('''SELECT t.* FROM tasks t
       WHERE t.id=? AND (?=1 OR t.is_archived=0) AND (?=1 OR t.is_deleted=0) AND NOT EXISTS
           (SELECT 1 FROM financial_commitments f WHERE f.task_id=t.id)''',
        (tid, 1 if include_archived else 0, 1 if include_deleted else 0)).fetchone()


def _allowed(task, admin):
    return bool(admin or (
        task['assigned_user_id'] is not None
        and int(task['assigned_user_id']) == int(session.get('user_id') or 0)
    ))


def _recalculate_steps(db, task, action='step'):
    count = db.execute('''SELECT COUNT(*) AS total, SUM(CASE WHEN is_done=1 THEN 1 ELSE 0 END) AS done
        FROM task_steps WHERE task_id=?''', (task['id'],)).fetchone()
    total = int(count['total'] or 0)
    done = int(count['done'] or 0)
    progress = round(100 * done / total) if total else 0
    old_progress = int(task['progress'] or 0)
    status = ('pending_review' if progress == 100 and total else
              'in_progress' if progress > 0 else 'not_started')
    db.execute('''UPDATE tasks SET progress=?,status=?,completed_at=NULL,updated_at=? WHERE id=?''',
               (progress, status, _now(), task['id']))
    _log(db, task['id'], action, f'{done} / {total} خطوة', old_progress, progress)


def _sync_task(db, task_id, open_ws, ws_upsert):
    """Keep existing tasks_manual Google Sheet id/title/date columns compatible."""
    try:
        ws, err = open_ws('tasks_manual')
        if err or not ws:
            return
        t = db.execute('SELECT id,title,due_date,created_at FROM tasks WHERE id=?', (task_id,)).fetchone()
        if t and not ws_upsert(ws, ['id','title','due_date','created_at'],
                               [t['id'], t['title'], t['due_date'] or '', t['created_at'] or ''], t['id']):
            print('Task Google Sheets sync failed:', task_id)
    except Exception as exc:
        print('Task Google Sheets sync error:', repr(exc))


def install_task_flow(app, get_db, login_required, permission_required,
                      ensure_financial_commitments_schema, ensure_employees_schema,
                      status_color, open_ws, ws_upsert, ws_delete_by_id,
                      ws_replace_all):
    """Install new dashboard without breaking original /tasks or linked commitments."""
    def is_admin():
        return session.get('username') == 'adm-es'

    def task_access(task):
        return _allowed(task, is_admin())

    def auto_alerts(db):
        alerts = []
        window = 45
        def parse(v):
            try: return date.fromisoformat((v or '').strip())
            except (ValueError, TypeError, AttributeError): return None
        def add(source, name, number, expiry):
            d = parse(expiry)
            if not d: return
            days_left = (d-date.today()).days
            if days_left > window: return
            alerts.append(dict(source=source,name=name,number=number or '-',
                               expiry=d.isoformat(),days_left=days_left,color=status_color(d)))
        for es in ('ES1', 'ES2', 'ES3'):
            for r in db.execute(f'SELECT record_type,record_number,expiry_date FROM records_{es.lower()}').fetchall():
                add(es,r['record_type'] or '',r['record_number'],r['expiry_date'])
        for emp in db.execute('''SELECT name_ar,passport_expiry,iqama_expiry,insurance_expiry,
                    contract_no,contract_expiry FROM employees''').fetchall():
            name = (emp['name_ar'] or '').strip()
            for label,field in [('جواز','passport_expiry'),('إقامة','iqama_expiry'),('تأمين','insurance_expiry'),('عقد','contract_expiry')]:
                add('الموظفين', f'انتهاء {label} {name}', emp['contract_no'] if field=='contract_expiry' else '-', emp[field])
        return sorted(alerts, key=lambda x: x['expiry'] or '9999-12-31')

    def dashboard():
        db = get_db()
        ensure_financial_commitments_schema(db)
        ensure_employees_schema(db)
        setup_task_schema(db)
        if request.method == 'POST':
            return task_create()
        admin = is_admin()
        uid = int(session.get('user_id') or 0)
        deleted = admin and request.args.get('deleted') == '1'
        archived = admin and not deleted and request.args.get('archived') == '1'
        params = [1 if archived else 0, 1 if deleted else 0]
        where = ['t.is_archived=?', 't.is_deleted=?', 'NOT EXISTS (SELECT 1 FROM financial_commitments f WHERE f.task_id=t.id)']
        if not admin:
            where.append('(t.assigned_user_id=? OR t.assigned_user_id IS NULL)')
            params.append(uid)
        search = request.args.get('q','').strip()[:120]
        priority = request.args.get('priority','').strip()
        status = request.args.get('status','').strip()
        branch = request.args.get('branch','').strip()
        assigned = request.args.get('assigned','').strip()
        if search:
            where.append('(t.title LIKE ? OR COALESCE(t.description,\'\') LIKE ?)')
            params += ['%'+search+'%', '%'+search+'%']
        if priority in PRIORITIES:
            where.append('t.priority=?');params.append(priority)
        if status in STATUSES:
            where.append('t.status=?');params.append(status)
        if branch in BRANCHES:
            where.append('t.branch_es=?');params.append(branch)
        if admin and assigned.isdigit():
            where.append('t.assigned_user_id=?');params.append(int(assigned))
        rows = db.execute('''SELECT t.*, u.username AS assignee_name,
             (SELECT COUNT(*) FROM task_steps s WHERE s.task_id=t.id) AS steps_total,
             (SELECT COUNT(*) FROM task_steps s WHERE s.task_id=t.id AND s.is_done=1) AS steps_done
             FROM tasks t LEFT JOIN users u ON u.id=t.assigned_user_id WHERE '''+' AND '.join(where)+'''
             ORDER BY CASE t.status WHEN 'blocked' THEN 0 WHEN 'pending_review' THEN 1 WHEN 'in_progress' THEN 2
                WHEN 'not_started' THEN 3 ELSE 4 END,
                CASE t.priority WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END,
                CASE WHEN t.due_date IS NULL OR t.due_date='' THEN 1 ELSE 0 END,
                t.due_date ASC, t.id DESC LIMIT 300''', params).fetchall()
        task_ids = [int(t['id']) for t in rows]
        steps_by = {tid: [] for tid in task_ids}
        notes_by = {tid: [] for tid in task_ids}
        if task_ids:
            marks = ','.join('?' for _ in task_ids)
            for step in db.execute(f'SELECT * FROM task_steps WHERE task_id IN ({marks}) ORDER BY sort_order,id',task_ids):
                steps_by[step['task_id']].append(step)
            # Load at most last 3 events per task for the visible cards
            for note in db.execute(f'SELECT * FROM task_activity WHERE task_id IN ({marks}) ORDER BY id DESC',task_ids):
                if len(notes_by[note['task_id']]) < 3:
                    notes_by[note['task_id']].append(note)
        count_all = len(rows)
        completed = sum(t['status']=='completed' for t in rows)
        pending = sum(t['status']=='pending_review' for t in rows)
        late = sum(bool(t['due_date'] and t['due_date']<date.today().isoformat() and t['status']!='completed') for t in rows)
        avg = round(sum(int(t['progress'] or 0) for t in rows)/count_all) if count_all else 0
        users = db.execute('SELECT id,username FROM users ORDER BY username').fetchall() if admin else []
        edit_id = request.args.get('edit','')
        edit_row = next((t for t in rows if str(t['id'])==edit_id),None) if admin else None
        commitments = db.execute('SELECT id,party,amount,task_id,created_at FROM financial_commitments ORDER BY id DESC').fetchall()
        try:
            alerts = auto_alerts(db)
        except Exception as exc:
            print('Task automatic alerts:',repr(exc));alerts=[]
        # Preserve the original automatic-alerts Google Sheets snapshot behavior.
        try:
            alert_headers=['source','name','number','expiry','days_left','color']
            alert_values=[[a[h] for h in alert_headers] for a in alerts]
            if not ws_replace_all('tasks_auto', alert_headers, alert_values):
                print('tasks_auto Google Sheets export was skipped or failed')
        except Exception as exc:
            print('Task automatic alerts sync:',repr(exc))
        return render_template('tasks.html',tasks=rows,rows=alerts,commitments=commitments,
            admin=admin,users=users,steps_by=steps_by,notes_by=notes_by,edit_row=edit_row,
            csrf_token_tasks=_csrf(),today=date.today().isoformat(),
            filters=dict(q=search,priority=priority,status=status,branch=branch,assigned=assigned,archived=archived,deleted=deleted),
            kpis=dict(total=count_all,completed=completed,pending=pending,late=late,average=avg),
            priorities=PRIORITIES,statuses=STATUSES,branches=BRANCHES)

    def task_create():
        if not is_admin():
            return render_template('no_permission.html'),403
        if not _token_valid():
            return 'رمز التحقق غير صالح. حدّث الصفحة وحاول مرة أخرى.',400
        db = get_db();setup_task_schema(db)
        title = (request.form.get('title') or '').strip()[:220]
        description = (request.form.get('description') or '').strip()[:2000]
        if not title:
            flash('عنوان المهمة مطلوب','danger');return redirect(url_for('tasks'))
        priority = request.form.get('priority','medium')
        if priority not in PRIORITIES: priority='medium'
        branch = request.form.get('branch_es')
        if branch not in BRANCHES: branch=None
        mode = request.form.get('progress_mode','manual')
        if mode not in ('manual','steps'): mode='manual'
        try:
            start=_date(request.form.get('start_date'))
            due=_date(request.form.get('due_date'))
            if start and due and due<start: raise ValueError('due before start')
        except ValueError:
            flash('تاريخ البداية أو الاستحقاق غير صحيح','danger');return redirect(url_for('tasks'))
        assigned=request.form.get('assigned_user_id','').strip()
        if assigned:
            if not assigned.isdigit() or not db.execute('SELECT 1 FROM users WHERE id=?',(int(assigned),)).fetchone():
                flash('الموظف المحدد غير موجود','danger');return redirect(url_for('tasks'))
            assigned=int(assigned)
        else: assigned=None
        steps=[s.strip()[:220] for s in (request.form.get('steps') or '').splitlines() if s.strip()][:50]
        if mode=='steps' and not steps:
            flash('أضف خطوة واحدة على الأقل لحساب الإنجاز تلقائيًا','danger');return redirect(url_for('tasks'))
        now=_now()
        with db:
            tid=db.execute('''INSERT INTO tasks(title,due_date,created_at,description,priority,status,progress,
                progress_mode,assigned_user_id,branch_es,start_date,created_by,updated_at,is_archived)
                VALUES(?,?,?, ?,?,'not_started',0, ?,?,?,?,?,?,0)''',
                (title,due,now,description,priority,mode,assigned,branch,start,session.get('username'),now)).lastrowid
            for i,step in enumerate(steps):
                db.execute('INSERT INTO task_steps(task_id,title,sort_order) VALUES(?,?,?)',(tid,step,i))
            _log(db,tid,'created','إنشاء المهمة',None,0)
        _sync_task(db,tid,open_ws,ws_upsert)
        flash('تمت إضافة المهمة وتحديد مسؤوليتها وأولويتها','success')
        return redirect(url_for('tasks'))

    def task_change(tid):
        if not _token_valid():
            return 'رمز التحقق غير صالح. حدّث الصفحة وحاول مرة أخرى.',400
        db=get_db();setup_task_schema(db)
        admin=is_admin()
        action=request.form.get('action','').strip()
        task=_manual_task(db,tid,include_archived=admin,include_deleted=admin and action=='restore_deleted')
        if not task: return 'المهمة غير موجودة أو مرتبطة بالتزام مالي',404
        if not task_access(task): return render_template('no_permission.html'),403
        if int(task['is_deleted'] or 0) and action!='restore_deleted': return 'المهمة في المحذوفات',409
        if action=='restore_deleted' and not int(task['is_deleted'] or 0): return 'المهمة ليست محذوفة',409
        if int(task['is_archived'] or 0) and action!='restore': return 'المهمة مؤرشفة',409
        old=int(task['progress'] or 0)
        if action in ('edit','archive','restore','delete','restore_deleted','approve','reopen','step_add','step_delete') and not admin:
            return render_template('no_permission.html'),403
        try:
            with db:
                if action=='edit':
                    title=(request.form.get('title') or '').strip()[:220]
                    if not title: raise ValueError('title')
                    desc=(request.form.get('description') or '').strip()[:2000]
                    priority=request.form.get('priority','medium')
                    branch=request.form.get('branch_es')
                    if priority not in PRIORITIES: raise ValueError('priority')
                    if branch not in BRANCHES: branch=None
                    start=_date(request.form.get('start_date'));due=_date(request.form.get('due_date'))
                    if start and due and due<start: raise ValueError('date range')
                    assigned=request.form.get('assigned_user_id','').strip()
                    if assigned:
                        if not assigned.isdigit() or not db.execute('SELECT 1 FROM users WHERE id=?',(int(assigned),)).fetchone():raise ValueError('assignee')
                        assigned=int(assigned)
                    else: assigned=None
                    mode=request.form.get('progress_mode','manual')
                    if mode not in ('manual','steps'): mode='manual'
                    step_count=db.execute('SELECT COUNT(*) AS c FROM task_steps WHERE task_id=?',(tid,)).fetchone()['c']
                    if mode=='steps' and not step_count: raise ValueError('steps needed')
                    db.execute('''UPDATE tasks SET title=?,description=?,priority=?,assigned_user_id=?,branch_es=?,
                        start_date=?,due_date=?,progress_mode=?,updated_at=? WHERE id=?''',
                        (title,desc,priority,assigned,branch,start,due,mode,_now(),tid))
                    _log(db,tid,'edited','تحديث بيانات المهمة',old,old)
                    if mode=='steps': _recalculate_steps(db,task,'steps_mode')
                elif action=='progress':
                    if task['status']=='completed' and not admin: return 'المهمة مكتملة؛ يلزم إعادة فتحها من الإدارة',409
                    if task['progress_mode']=='steps': return 'نسبة هذه المهمة تُحسب تلقائيًا من خطواتها',400
                    n=_int_progress(request.form.get('progress'))
                    status='pending_review' if n==100 else 'in_progress' if n else 'not_started'
                    note=(request.form.get('note') or '').strip()[:1000]
                    db.execute('UPDATE tasks SET progress=?,status=?,completed_at=NULL,updated_at=? WHERE id=?',(n,status,_now(),tid))
                    _log(db,tid,'progress',note or 'تحديث نسبة الإنجاز',old,n)
                elif action=='blocked':
                    if task['status']=='completed' and not admin: return 'المهمة مكتملة',409
                    note=(request.form.get('note') or '').strip()[:1000]
                    if not note: raise ValueError('note')
                    db.execute("UPDATE tasks SET status='blocked',completed_at=NULL,updated_at=? WHERE id=?",(_now(),tid))
                    _log(db,tid,'blocked',note,old,old)
                elif action=='note':
                    note=(request.form.get('note') or '').strip()[:1000]
                    if not note: raise ValueError('note')
                    _log(db,tid,'note',note,old,old)
                    db.execute('UPDATE tasks SET updated_at=? WHERE id=?',(_now(),tid))
                elif action=='approve':
                    if old<100: raise ValueError('not ready')
                    db.execute("UPDATE tasks SET status='completed',completed_at=?,updated_at=? WHERE id=?",(_now(),_now(),tid))
                    _log(db,tid,'approved','اعتماد الإدارة لإكمال المهمة',old,old)
                elif action=='reopen':
                    new_status='in_progress' if old>0 else 'not_started'
                    db.execute('UPDATE tasks SET status=?,completed_at=NULL,updated_at=? WHERE id=?',(new_status,_now(),tid))
                    _log(db,tid,'reopened','إعادة فتح المهمة',old,old)
                elif action=='delete':
                    db.execute('''UPDATE tasks SET is_deleted=1,deleted_at=?,deleted_by=?,updated_at=?
                        WHERE id=? AND is_deleted=0 AND is_archived=0''',
                        (_now(),session.get('username'),_now(),tid))
                    _log(db,tid,'deleted','نقل المهمة إلى المحذوفات بواسطة الإدارة',old,old)
                elif action=='restore_deleted':
                    db.execute('''UPDATE tasks SET is_deleted=0,deleted_at=NULL,deleted_by=NULL,updated_at=?
                        WHERE id=? AND is_deleted=1''',(_now(),tid))
                    _log(db,tid,'restored_deleted','استعادة المهمة من المحذوفات',old,old)
                elif action=='archive':
                    db.execute('UPDATE tasks SET is_archived=1,updated_at=? WHERE id=?',(_now(),tid))
                    _log(db,tid,'archived','أرشفة المهمة',old,old)
                elif action=='restore':
                    db.execute('UPDATE tasks SET is_archived=0,updated_at=? WHERE id=?',(_now(),tid))
                    _log(db,tid,'restored','استعادة المهمة',old,old)
                elif action=='step_add':
                    name=(request.form.get('step_title') or '').strip()[:220]
                    if not name: raise ValueError('step title')
                    count=db.execute('SELECT COUNT(*) AS c FROM task_steps WHERE task_id=?',(tid,)).fetchone()['c']
                    if count>=50: raise ValueError('max steps')
                    db.execute('INSERT INTO task_steps(task_id,title,sort_order) VALUES(?,?,?)',(tid,name,count))
                    if task['progress_mode']=='steps': _recalculate_steps(db,task,'step_added')
                    else: _log(db,tid,'step_added',name,old,old)
                elif action=='step_toggle':
                    if task['status']=='completed' and not admin: return 'المهمة مكتملة',409
                    sid=request.form.get('step_id','')
                    if not sid.isdigit(): raise ValueError('step id')
                    step=db.execute('SELECT * FROM task_steps WHERE id=? AND task_id=?',(int(sid),tid)).fetchone()
                    if not step: return 'الخطوة غير موجودة',404
                    now_done=0 if step['is_done'] else 1
                    db.execute('''UPDATE task_steps SET is_done=?,completed_at=?,completed_by=? WHERE id=?''',
                               (now_done,_now() if now_done else None,session.get('username') if now_done else None,int(sid)))
                    if task['progress_mode']=='steps': _recalculate_steps(db,task,'step_changed')
                    else: _log(db,tid,'step_changed',step['title']+' : '+('تم' if now_done else 'ملغى'),old,old)
                elif action=='step_delete':
                    sid=request.form.get('step_id','')
                    if not sid.isdigit(): raise ValueError('step id')
                    db.execute('DELETE FROM task_steps WHERE id=? AND task_id=?',(int(sid),tid))
                    if task['progress_mode']=='steps': _recalculate_steps(db,task,'step_removed')
                    else: _log(db,tid,'step_removed','إزالة خطوة',old,old)
                else:
                    return 'إجراء غير معروف',400
        except (ValueError,TypeError) as exc:
            flash('تعذر تنفيذ العملية: تحقق من الحقول المطلوبة','warning')
            return redirect(url_for('tasks'))
        if action in ('edit','archive','restore','delete','restore_deleted'):
            if action in ('archive','delete'):
                try:
                    ws,err=open_ws('tasks_manual')
                    if not err and ws:ws_delete_by_id(ws,tid)
                except Exception as exc:print('Task Sheets archive:',repr(exc))
            else:_sync_task(db,tid,open_ws,ws_upsert)
        if action=='delete':
            flash('نُقلت المهمة إلى المحذوفات، ويمكن للإدارة استعادتها.','success')
            return redirect(url_for('tasks'))
        if action=='restore_deleted':
            flash('تمت استعادة المهمة مع خطواتها وسجل إنجازها.','success')
            return redirect(url_for('tasks',deleted=1))
        flash('تم تحديث المهمة وحفظ سجل التغيير','success')
        return redirect(url_for('tasks',archived=1 if action=='archive' else 0))

    # Reuse original endpoint names so all existing menu links keep working.
    app.view_functions['tasks'] = login_required(permission_required('tasks')(dashboard))
    app.view_functions['task_delete'] = login_required(permission_required('tasks')(
        lambda tid: task_change_deprecated_delete(tid)))

    def task_change_deprecated_delete(tid):
        # Existing post/delete forms must never permanently delete data.
        if not is_admin():return render_template('no_permission.html'),403
        if not _token_valid():return 'رمز التحقق غير صالح',400
        # The new UI posts to task_flow_action; legacy delete route archives.
        from flask import request as req
        # Mark as archive by a wrapper; avoid modifying immutable form payload.
        db=get_db();setup_task_schema(db)
        t=_manual_task(db,tid)
        if not t:return 'المهمة غير موجودة',404
        with db:
            db.execute('UPDATE tasks SET is_archived=1,updated_at=? WHERE id=?',(_now(),tid))
            _log(db,tid,'archived','أرشفة المهمة عبر رابط قديم',t['progress'],t['progress'])
        return redirect(url_for('tasks',archived=1))

    @app.route('/tasks/<int:tid>/action',methods=['POST'])
    @login_required
    @permission_required('tasks')
    def task_flow_action(tid):
        return task_change(tid)

    return setup_task_schema
