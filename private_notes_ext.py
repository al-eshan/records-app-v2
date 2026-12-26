# -*- coding: utf-8 -*-
"""Private admin-only notes with a separately configured hashed access PIN.

No default PIN. Every server-side action verifies the administrator identity,
private unlock and form CSRF. Notes are never returned by a locked route.
"""
import hashlib
import hmac
import secrets
import time
from functools import wraps

from flask import (flash, redirect, render_template, request, session, url_for)
from werkzeug.security import generate_password_hash, check_password_hash

PIN_MIN, PIN_MAX = 6, 12
UNLOCK_SECONDS = 15 * 60
MAX_ATTEMPTS = 5
LOCK_SECONDS = 15 * 60


def install_private_notes(app, get_db, master_username):
    def ready():
        db = get_db()
        db.execute('''CREATE TABLE IF NOT EXISTS private_notes_config (
            id INTEGER PRIMARY KEY CHECK (id=1),
            pin_hash TEXT NOT NULL,
            changed_at TEXT NOT NULL DEFAULT (datetime('now'))
        )''')
        db.execute('''CREATE TABLE IF NOT EXISTS private_notes_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            created_by TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT,
            deleted_at TEXT
        )''')
        db.execute('''CREATE TABLE IF NOT EXISTS private_notes_pin_attempts (
            username TEXT PRIMARY KEY,
            failures INTEGER NOT NULL DEFAULT 0,
            locked_until INTEGER NOT NULL DEFAULT 0
        )''')
        db.commit()
        return db

    def admin():
        return bool(session.get('logged_in') and session.get('username') == master_username)

    def deny():
        if not session.get('logged_in'):
            return redirect(url_for('login'))
        return render_template('no_permission.html'), 403

    def csrf():
        if not session.get('_private_notes_csrf'):
            session['_private_notes_csrf'] = secrets.token_urlsafe(32)
        return session['_private_notes_csrf']

    def valid_form():
        a = session.get('_private_notes_csrf', '')
        b = request.form.get('csrf_token', '')
        return bool(a and b and hmac.compare_digest(a, b))

    def settings(db):
        return db.execute('SELECT pin_hash FROM private_notes_config WHERE id=1').fetchone()

    def grant_signature(pin_hash):
        payload = f'{pin_hash}|{session.get("user_id", "")}|private-notes-v1'
        return hashlib.sha256(payload.encode('utf-8')).hexdigest()

    def unlocked(row):
        if not row:
            return False
        a = session.get('_private_notes_grant') or ''
        expires = int(session.get('_private_notes_until') or 0)
        if expires < int(time.time()) or not a:
            session.pop('_private_notes_grant', None)
            session.pop('_private_notes_until', None)
            return False
        return hmac.compare_digest(a, grant_signature(row['pin_hash']))

    def pin_ok(pin):
        return isinstance(pin, str) and pin.isascii() and pin.isdigit() and PIN_MIN <= len(pin) <= PIN_MAX

    def attempts(db):
        row = db.execute('SELECT failures,locked_until FROM private_notes_pin_attempts WHERE username=?',
                         (master_username,)).fetchone()
        if row and int(row['locked_until']) <= int(time.time()) and row['locked_until']:
            with db:
                db.execute('DELETE FROM private_notes_pin_attempts WHERE username=?', (master_username,))
            return None
        return row

    @app.after_request
    def no_private_note_caching(response):
        if request.path.startswith('/private-notes'):
            response.headers['Cache-Control'] = 'no-store, private, max-age=0'
            response.headers['Pragma'] = 'no-cache'
            response.headers['X-Frame-Options'] = 'DENY'
            response.headers['Referrer-Policy'] = 'no-referrer'
        return response

    @app.route('/private-notes', methods=['GET', 'POST'])
    def private_notes():
        if not admin():
            return deny()
        db = ready()
        row = settings(db)
        csrf()
        if request.method == 'POST':
            if not valid_form():
                return render_template('no_permission.html'), 403
            action = request.form.get('action', '')
            if action == 'setup':
                if row:
                    return render_template('no_permission.html'), 403
                pin = request.form.get('pin', '')
                if not pin_ok(pin) or pin != request.form.get('confirm_pin'):
                    flash('اختر رقمًا سريًا من 6 إلى 12 رقمًا وأكّد مطابقته.', 'danger')
                else:
                    with db:
                        db.execute('INSERT OR IGNORE INTO private_notes_config(id,pin_hash) VALUES (1,?)',
                                   (generate_password_hash(pin, method='scrypt'),))
                    flash('تم إعداد الرقم السري الخاص. أدخله لفتح الملاحظات.', 'success')
                return redirect(url_for('private_notes'))
            if not row:
                return render_template('no_permission.html'), 403
            if action == 'reset_pin':
                # An administrator who forgot the separate PIN can reset it
                # only by re-authenticating with their CURRENT account password.
                # This remains available during the ordinary PIN lockout.
                now = int(time.time())
                reset_key = master_username + ':private-pin-reset'
                reset_attempt = db.execute('''SELECT failures,locked_until
                    FROM private_notes_pin_attempts WHERE username=?''',
                    (reset_key,)).fetchone()
                if reset_attempt and int(reset_attempt['locked_until']) > now:
                    flash('تم إيقاف إعادة التعيين مؤقتًا بسبب محاولات كلمة مرور غير صحيحة.', 'danger')
                    return redirect(url_for('private_notes'))
                account = db.execute('''SELECT password_hash FROM users
                    WHERE id=? AND username=?''',
                    (session.get('user_id'), master_username)).fetchone()
                account_password = request.form.get('account_password', '')
                if not account or not account_password or not check_password_hash(
                        account['password_hash'], account_password):
                    # A completed lockout restarts the password-attempt count.
                    failures = (int(reset_attempt['failures']) + 1
                                if reset_attempt and not int(reset_attempt['locked_until'])
                                else 1)
                    locked_until = now + LOCK_SECONDS if failures >= MAX_ATTEMPTS else 0
                    with db:
                        db.execute('''INSERT INTO private_notes_pin_attempts
                            (username,failures,locked_until) VALUES (?,?,?)
                            ON CONFLICT(username) DO UPDATE SET
                              failures=excluded.failures,locked_until=excluded.locked_until''',
                            (reset_key, failures, locked_until))
                    flash('كلمة مرور حساب الإدارة غير صحيحة.' if not locked_until else
                          'تجاوزت محاولات التحقق من كلمة المرور؛ تم إيقاف إعادة التعيين مؤقتًا.', 'danger')
                    return redirect(url_for('private_notes'))
                new_pin = request.form.get('new_pin', '')
                if not pin_ok(new_pin) or new_pin != request.form.get('confirm_pin', ''):
                    flash('أدخل رقمًا سريًا جديدًا من 6 إلى 12 رقمًا مع تأكيد مطابقته.', 'danger')
                    return redirect(url_for('private_notes'))
                with db:
                    changed = db.execute('''UPDATE private_notes_config
                        SET pin_hash=?,changed_at=datetime('now') WHERE id=1''',
                        (generate_password_hash(new_pin, method='scrypt'),)).rowcount
                    if changed != 1:
                        raise RuntimeError('Private PIN configuration was not updated.')
                    db.execute('DELETE FROM private_notes_pin_attempts WHERE username IN (?,?)',
                               (master_username, reset_key))
                # All existing unlock grants are invalidated by the hash change.
                session.pop('_private_notes_grant', None)
                session.pop('_private_notes_until', None)
                flash('تم تعيين رقم سري جديد. ملاحظاتك السابقة محفوظة كما هي.', 'success')
                return redirect(url_for('private_notes'))
            if action == 'unlock':
                fail = attempts(db)
                if fail and int(fail['locked_until']) > int(time.time()):
                    flash('تم إيقاف المحاولات مؤقتًا بعد إدخالات خاطئة متكررة. أعد المحاولة لاحقًا.', 'warning')
                    return redirect(url_for('private_notes'))
                pin = request.form.get('pin', '')
                if pin_ok(pin) and check_password_hash(row['pin_hash'], pin):
                    with db:
                        db.execute('DELETE FROM private_notes_pin_attempts WHERE username=?', (master_username,))
                    session['_private_notes_grant'] = grant_signature(row['pin_hash'])
                    session['_private_notes_until'] = int(time.time()) + UNLOCK_SECONDS
                    return redirect(url_for('private_notes'))
                old = int(fail['failures']) if fail else 0
                new_count = old + 1
                locked = int(time.time()) + LOCK_SECONDS if new_count >= MAX_ATTEMPTS else 0
                with db:
                    db.execute('''INSERT INTO private_notes_pin_attempts(username,failures,locked_until)
                                  VALUES (?,?,?) ON CONFLICT(username) DO UPDATE
                                  SET failures=excluded.failures,locked_until=excluded.locked_until''',
                               (master_username, new_count, locked))
                flash('الرقم السري غير صحيح.' if not locked else
                      'تجاوزت عدد المحاولات؛ تم قفل الدخول مؤقتًا.', 'danger')
                return redirect(url_for('private_notes'))
            if action == 'lock':
                session.pop('_private_notes_grant', None)
                session.pop('_private_notes_until', None)
                flash('تم قفل التطبيق الخاص.', 'info')
                return redirect(url_for('private_notes'))
            if not unlocked(row):
                return render_template('no_permission.html'), 403
            if action == 'save':
                title = (request.form.get('title') or '').strip()[:160]
                body = (request.form.get('body') or '').strip()[:20000]
                raw_id = request.form.get('note_id', '0')
                note_id = int(raw_id) if raw_id.isdigit() else 0
                if not title or not body:
                    flash('عنوان الملاحظة ومحتواها مطلوبان.', 'warning')
                else:
                    with db:
                        if note_id:
                            updated = db.execute('''UPDATE private_notes_items SET title=?,body=?,updated_at=datetime('now')
                                WHERE id=? AND deleted_at IS NULL''', (title,body,note_id)).rowcount
                            flash('تم تحديث الملاحظة.' if updated else 'الملاحظة غير موجودة.',
                                  'success' if updated else 'danger')
                        else:
                            db.execute('''INSERT INTO private_notes_items(title,body,created_by) VALUES (?,?,?)''',
                                       (title,body,session['username']))
                            flash('تم حفظ الملاحظة.', 'success')
                return redirect(url_for('private_notes'))
            if action in ('delete', 'restore'):
                raw_id = request.form.get('note_id','')
                note_id = int(raw_id) if raw_id.isdigit() else 0
                if not note_id:
                    return render_template('no_permission.html'), 403
                with db:
                    if action == 'delete':
                        changed = db.execute('''UPDATE private_notes_items SET deleted_at=datetime('now')
                            WHERE id=? AND deleted_at IS NULL''', (note_id,)).rowcount
                    else:
                        changed = db.execute('''UPDATE private_notes_items SET deleted_at=NULL
                            WHERE id=? AND deleted_at IS NOT NULL''', (note_id,)).rowcount
                flash('تم نقل الملاحظة إلى المحذوفات.' if action=='delete' and changed else
                      'تمت استعادة الملاحظة.' if changed else 'لا يمكن تنفيذ العملية.',
                      'success' if changed else 'warning')
                return redirect(url_for('private_notes'))
            if action == 'change_pin':
                current = request.form.get('current_pin', '')
                new = request.form.get('new_pin', '')
                if not pin_ok(current) or not check_password_hash(row['pin_hash'],current):
                    flash('الرقم السري الحالي غير صحيح.', 'danger')
                elif not pin_ok(new) or new != request.form.get('confirm_pin', ''):
                    flash('الرقم الجديد يجب أن يكون من 6 إلى 12 رقمًا ومطابقًا للتأكيد.', 'danger')
                else:
                    with db:
                        db.execute('''UPDATE private_notes_config SET pin_hash=?,changed_at=datetime('now') WHERE id=1''',
                                   (generate_password_hash(new,method='scrypt'),))
                    session.pop('_private_notes_grant', None)
                    session.pop('_private_notes_until', None)
                    flash('تغيّر الرقم السري؛ يلزم الدخول مجددًا.', 'success')
                return redirect(url_for('private_notes'))
            return render_template('no_permission.html'), 403

        if not row:
            return render_template('private_notes_lock.html',stage='setup',csrf_token=csrf(),locked=False)
        if not unlocked(row):
            lock = attempts(db)
            locked = bool(lock and int(lock['locked_until']) > int(time.time()))
            return render_template('private_notes_lock.html',stage='unlock',csrf_token=csrf(),locked=locked)
        edit_id = request.args.get('edit','')
        item = None
        if edit_id.isdigit():
            item = db.execute('SELECT * FROM private_notes_items WHERE id=? AND deleted_at IS NULL',
                              (int(edit_id),)).fetchone()
        q = (request.args.get('q') or '').strip()[:100]
        if q:
            notes = db.execute('''SELECT * FROM private_notes_items WHERE deleted_at IS NULL
                AND (title LIKE ? OR body LIKE ?) ORDER BY id DESC LIMIT 500''',
                (f'%{q}%',f'%{q}%')).fetchall()
        else:
            notes = db.execute('''SELECT * FROM private_notes_items WHERE deleted_at IS NULL ORDER BY id DESC LIMIT 500''').fetchall()
        deleted = db.execute('''SELECT * FROM private_notes_items WHERE deleted_at IS NOT NULL ORDER BY id DESC LIMIT 100''').fetchall()
        return render_template('private_notes.html',notes=notes,deleted=deleted,edit=item,
                               q=q,csrf_token=csrf())

    return {'setup': ready}