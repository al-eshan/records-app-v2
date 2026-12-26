# -*- coding: utf-8 -*-
"""Two permission-controlled internal document libraries, stored in SQLite.

Document bytes are kept in the same database as the application so the
existing database export includes them. No public/static upload paths exist.
"""
from __future__ import annotations

from io import BytesIO
import hashlib
import hmac
import os
import secrets
import sqlite3
import zipfile

from flask import (
    flash, redirect, render_template, request, send_file, session, url_for,
)

# Keep uploads conservative because database backups will include file bytes.
MAX_FILE_BYTES = 12 * 1024 * 1024
MAX_BATCH_BYTES = 45 * 1024 * 1024
MAX_FILES_PER_BATCH = 8
PER_PAGE = 35

MIMES = {
    '.pdf': 'application/pdf',
    '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png',
    '.webp': 'image/webp', '.gif': 'image/gif',
    '.heic': 'image/heic', '.heif': 'image/heif',
    '.doc': 'application/msword',
    '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    '.xls': 'application/vnd.ms-excel',
    '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    '.ppt': 'application/vnd.ms-powerpoint',
    '.pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    '.txt': 'text/plain', '.csv': 'text/csv',
}
IMAGE_MIMES = {'image/jpeg', 'image/png', 'image/webp', 'image/gif'}
PREVIEW_MIMES = IMAGE_MIMES | {'application/pdf'}
CATEGORIES = {
    'records': ('السجل التجاري', 'رخصة', 'شهادة', 'مستند حكومي', 'عقد', 'تفويض', 'فاتورة', 'أخرى'),
    'employees': ('عقد عمل', 'إقامة', 'جواز سفر', 'تأمين طبي', 'رخصة عمل', 'شهادة', 'إجازة', 'أخرى'),
}
BRANCHES = ('عام', 'ES1', 'ES2', 'ES3')


def _clean_filename(name):
    filename = (name or '').replace('\\', '/').split('/')[-1]
    filename = ''.join(ch for ch in filename if ch.isprintable() and ch not in '\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069')
    return filename.strip(' .')[:180]


def _valid_file_data(extension, data):
    """Allow listed types only and verify binary signatures when applicable."""
    if extension in ('.jpg', '.jpeg'):
        return data.startswith(b'\xff\xd8\xff')
    if extension == '.png':
        return data.startswith(b'\x89PNG\r\n\x1a\n')
    if extension == '.gif':
        return data[:6] in (b'GIF87a', b'GIF89a')
    if extension == '.webp':
        return data[:4] == b'RIFF' and data[8:12] == b'WEBP'
    if extension == '.pdf':
        return data[:1024].lstrip().startswith(b'%PDF-')
    if extension in ('.heic', '.heif'):
        return data[4:8] == b'ftyp' and data[8:12] in (
            b'heic', b'heix', b'hevc', b'hevx', b'mif1', b'msf1',
        )
    if extension in ('.doc', '.xls', '.ppt'):
        return data.startswith(b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1')
    if extension in ('.docx', '.xlsx', '.pptx'):
        if not data.startswith(b'PK'):
            return False
        try:
            with zipfile.ZipFile(BytesIO(data)) as z:
                names = z.namelist()
                required = {
                    '.docx': 'word/document.xml',
                    '.xlsx': 'xl/workbook.xml',
                    '.pptx': 'ppt/presentation.xml',
                }[extension]
                return (len(names) <= 2048 and '[Content_Types].xml' in names
                        and required in names)
        except (ValueError, OSError, zipfile.BadZipFile):
            return False
    if extension in ('.txt', '.csv'):
        # Reject binary disguised as text, but accept UTF-8/Arabic legacy CSV.
        return b'\x00' not in data[:65536]
    return False


def install_document_libraries(app, get_db, master_username):
    def manager():
        return session.get('username') == master_username

    def authorized(scope):
        if scope not in CATEGORIES:
            return False
        if not session.get('logged_in'):
            return False
        return manager() or bool((session.get('perms') or {}).get(
            'records_home' if scope == 'records' else 'employees'
        ))

    def deny(scope):
        if not session.get('logged_in'):
            return redirect(url_for('login'))
        return render_template('no_permission.html'), 403

    def csrf_token():
        if not session.get('_document_libraries_csrf'):
            session['_document_libraries_csrf'] = secrets.token_hex(32)
        return session['_document_libraries_csrf']

    def valid_csrf():
        actual = request.form.get('csrf_token') or ''
        expected = session.get('_document_libraries_csrf') or ''
        return bool(expected and hmac.compare_digest(expected, actual))

    def ready():
        db = get_db()
        db.execute('''CREATE TABLE IF NOT EXISTS portal_documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scope TEXT NOT NULL CHECK(scope IN ('records','employees')),
            title TEXT NOT NULL,
            category TEXT NOT NULL,
            reference_name TEXT,
            branch_name TEXT,
            note TEXT,
            file_name TEXT NOT NULL,
            mime_type TEXT NOT NULL,
            bytes_count INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            content BLOB NOT NULL,
            uploaded_by TEXT NOT NULL,
            uploaded_at TEXT NOT NULL DEFAULT (datetime('now')),
            deleted_by TEXT,
            deleted_at TEXT
        )''')
        db.execute('''CREATE INDEX IF NOT EXISTS idx_portal_documents_scope
                      ON portal_documents(scope,deleted_at,id)''')
        db.commit()
        return db

    # Static URL is necessary: /records/<kind> otherwise matches 'documents'.
    @app.route('/employees/documents', defaults={'scope': 'employees'}, methods=['GET'])
    @app.route('/records/documents', defaults={'scope': 'records'}, methods=['GET'])
    def document_library(scope):
        if not authorized(scope):
            return deny(scope)
        db = ready()
        q = (request.args.get('q') or '').strip()[:120]
        category = (request.args.get('category') or '').strip()
        branch = (request.args.get('branch') or '').strip()
        trash = request.args.get('trash') == '1' and manager()
        try:
            page = max(1, min(int(request.args.get('page') or 1), 10000))
        except ValueError:
            page = 1
        where = ['scope=?', 'deleted_at IS NOT NULL' if trash else 'deleted_at IS NULL']
        params = [scope]
        if q:
            where.append('''(title LIKE ? OR file_name LIKE ? OR
                            reference_name LIKE ? OR note LIKE ?)''')
            like = '%' + q.replace('%', '\\%').replace('_', '\\_') + '%'
            # Literal search (not wildcard query).
            where[-1] = where[-1].replace('LIKE ?', "LIKE ? ESCAPE '\\'")
            params.extend([like] * 4)
        if category and category in CATEGORIES[scope]:
            where.append('category=?')
            params.append(category)
        if scope == 'records' and branch in BRANCHES:
            where.append('branch_name=?')
            params.append(branch)
        sql_where = ' AND '.join(where)
        count = db.execute('SELECT COUNT(*) FROM portal_documents WHERE ' + sql_where, params).fetchone()[0]
        page = min(page, max(1, (count + PER_PAGE - 1) // PER_PAGE))
        items = db.execute('''SELECT id,title,category,reference_name,branch_name,note,
            file_name,mime_type,bytes_count,uploaded_by,uploaded_at,deleted_by,deleted_at
            FROM portal_documents WHERE ''' + sql_where +
            ' ORDER BY id DESC LIMIT ? OFFSET ?', params + [PER_PAGE, (page-1)*PER_PAGE]).fetchall()
        return render_template('document_library.html', scope=scope, items=items,
                               page=page, total=count, per_page=PER_PAGE, trash=trash,
                               query=q, selected_category=category, selected_branch=branch,
                               categories=CATEGORIES[scope], branches=BRANCHES,
                               admin=manager(), csrf_token=csrf_token(),
                               max_mb=MAX_FILE_BYTES // (1024*1024),
                               image_mimes=IMAGE_MIMES)

    @app.route('/<scope>/documents/upload', methods=['POST'])
    def document_upload(scope):
        if not authorized(scope):
            return deny(scope)
        if not valid_csrf():
            return render_template('no_permission.html'), 403
        title = (request.form.get('title') or '').strip()[:160]
        category = (request.form.get('category') or '').strip()
        reference_name = (request.form.get('reference_name') or '').strip()[:160]
        branch_name = (request.form.get('branch_name') or 'عام').strip() if scope == 'records' else ''
        note = (request.form.get('note') or '').strip()[:500]
        files = [f for f in request.files.getlist('files') if f and f.filename]
        if not title or category not in CATEGORIES[scope] or (scope == 'records' and branch_name not in BRANCHES):
            flash('أدخل عنوان المستند وحدد نوعه والفرع بشكل صحيح.', 'danger')
            return redirect(url_for('document_library', scope=scope))
        if not files or len(files) > MAX_FILES_PER_BATCH:
            flash('اختر من 1 إلى 8 ملفات في كل عملية رفع.', 'danger')
            return redirect(url_for('document_library', scope=scope))
        prepared = []
        total = 0
        for f in files:
            name = _clean_filename(f.filename)
            extension = os.path.splitext(name)[1].lower()
            if not name or extension not in MIMES:
                flash('امتداد ملف غير مسموح. استخدم PDF أو الصور أو ملفات Office أو TXT/CSV.', 'danger')
                return redirect(url_for('document_library', scope=scope))
            body = f.stream.read(MAX_FILE_BYTES + 1)
            if not body or len(body) > MAX_FILE_BYTES:
                flash('الملف فارغ أو يتجاوز الحد الأقصى 12 ميجابايت لكل ملف.', 'danger')
                return redirect(url_for('document_library', scope=scope))
            if not _valid_file_data(extension, body):
                flash('الملف لا يطابق امتداده أو تنسيقه غير مدعوم: ' + name, 'danger')
                return redirect(url_for('document_library', scope=scope))
            total += len(body)
            if total > MAX_BATCH_BYTES:
                flash('الحد الأقصى لمجموع ملفات العملية 45 ميجابايت.', 'danger')
                return redirect(url_for('document_library', scope=scope))
            prepared.append((name, MIMES[extension], body, hashlib.sha256(body).hexdigest()))
        db = ready()
        with db:
            for name, mime, body, sha in prepared:
                db.execute('''INSERT INTO portal_documents
                    (scope,title,category,reference_name,branch_name,note,
                     file_name,mime_type,bytes_count,sha256,content,uploaded_by)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',
                    (scope, title, category, reference_name, branch_name, note,
                     name, mime, len(body), sha, sqlite3.Binary(body),session.get('username') or ''))
        flash('تم حفظ ' + str(len(prepared)) + ' ملف/ملفات في مستندات ' + ('السجلات' if scope == 'records' else 'الموظفين') + '.', 'success')
        return redirect(url_for('document_library', scope=scope))

    @app.route('/<scope>/documents/file/<int:document_id>', methods=['GET'])
    def document_file(scope, document_id):
        if not authorized(scope):
            return deny(scope)
        db = ready()
        doc = db.execute('''SELECT file_name,mime_type,content FROM portal_documents
            WHERE scope=? AND id=? AND deleted_at IS NULL''',(scope, document_id)).fetchone()
        if not doc:
            return render_template('no_permission.html'), 404
        preview = request.args.get('preview') == '1' and doc['mime_type'] in PREVIEW_MIMES
        response = send_file(BytesIO(doc['content']), mimetype=doc['mime_type'],
                             download_name=doc['file_name'], as_attachment=not preview,
                             max_age=0)
        response.headers['Cache-Control'] = 'private, no-store, max-age=0'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Referrer-Policy'] = 'no-referrer'
        return response

    @app.route('/<scope>/documents/delete/<int:document_id>', methods=['POST'])
    def document_delete(scope, document_id):
        if not authorized(scope):
            return deny(scope)
        if not valid_csrf():
            return render_template('no_permission.html'), 403
        db = ready()
        with db:
            changed = db.execute('''UPDATE portal_documents
                SET deleted_by=?,deleted_at=datetime('now')
                WHERE scope=? AND id=? AND deleted_at IS NULL''',
                (session.get('username') or '',scope,document_id)).rowcount
        flash('نُقل المستند إلى المحذوفات ويمكن للإدارة استعادته.' if changed else 'لم يُعثر على المستند.',
              'success' if changed else 'warning')
        return redirect(url_for('document_library',scope=scope))

    @app.route('/<scope>/documents/restore/<int:document_id>', methods=['POST'])
    def document_restore(scope, document_id):
        if not authorized(scope) or not manager():
            return deny(scope)
        if not valid_csrf():
            return render_template('no_permission.html'), 403
        db = ready()
        with db:
            changed = db.execute('''UPDATE portal_documents SET deleted_at=NULL,deleted_by=NULL
                WHERE scope=? AND id=? AND deleted_at IS NOT NULL''',(scope,document_id)).rowcount
        flash('تمت استعادة المستند.' if changed else 'تعذر استعادة المستند.',
              'success' if changed else 'warning')
        return redirect(url_for('document_library',scope=scope,trash=1))

    return {'setup':ready}