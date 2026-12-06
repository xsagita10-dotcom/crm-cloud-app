import os
import json
import urllib.parse
from datetime import datetime, timedelta, timezone
import requests
from flask import Flask, request, jsonify
from supabase import create_client, Client
from google import genai
from google.genai import types

app = Flask(__name__)

TELEGRAM_TOKEN = os.environ.get('TELEGRAM_TOKEN', '').strip()
SUPABASE_URL = os.environ.get('SUPABASE_URL', '').strip()
SUPABASE_KEY = os.environ.get('SUPABASE_KEY', '').strip()
GEMINI_API_KEY = os.environ.get('GEMINI_API_KEY', '').strip()
ALLOWED_TELEGRAM_IDS = str(os.environ.get('ALLOWED_TELEGRAM_IDS', ''))

if SUPABASE_URL.endswith('/'): SUPABASE_URL = SUPABASE_URL[:-1]
if SUPABASE_URL.endswith('/rest/v1'): SUPABASE_URL = SUPABASE_URL.replace('/rest/v1', '')

supabase = None
if SUPABASE_URL and SUPABASE_KEY:
    try: supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
    except Exception as e: print(f"Error Supabase: {e}")

ai_client = None
if GEMINI_API_KEY:
    try: ai_client = genai.Client(api_key=GEMINI_API_KEY)
    except Exception as e: print(f"Error Gemini: {e}")

def remove_storage_files_from_urls(urls_list):
    """Hapus file fisik dari bucket documents Supabase berdasarkan daftar URL"""
    if not supabase or not urls_list:
        return
    file_names = []
    for u in urls_list:
        if u and '/storage/v1/object/public/documents/' in u:
            fname = u.split('/storage/v1/object/public/documents/')[-1].split('?')[0]
            if fname:
                file_names.append(fname)
    if file_names:
        try:
            supabase.storage.from_('documents').remove(file_names)
        except Exception:
            pass

NO_OWNER_COMPANY = '__NO_OWNER__'

def get_or_create_no_owner_customer_id():
    """Ambil atau buat record internal untuk menampung proyek yang belum memiliki pemilik"""
    if not supabase:
        return None
    res = supabase.table('customers').select('id').eq('perusahaan', NO_OWNER_COMPANY).execute()
    if res.data:
        return res.data[0]['id']
    ins = supabase.table('customers').insert({
        "perusahaan": NO_OWNER_COMPANY,
        "nama_customer": "",
        "posisi": "",
        "no_telepon": "",
        "alamat": "",
        "nama_projek": "",
        "status_projek": "",
        "dibawa_oleh": "",
        "status_kerjasama": "System"
    }).execute()
    if ins.data:
        return ins.data[0]['id']
    res2 = supabase.table('customers').select('id').eq('perusahaan', NO_OWNER_COMPANY).execute()
    return res2.data[0]['id'] if res2.data else None

def transfer_project_documents_owner(old_owner_id, new_owner_id, proj_name):
    """Pindahkan kepemilikan dokumen proyek saat pemilik proyek diubah"""
    if not supabase or not old_owner_id or not new_owner_id or str(old_owner_id) == str(new_owner_id):
        return
    p_clean = (proj_name or '').strip().lower()
    if not p_clean:
        return
    try:
        d_res = supabase.table('documents').select('id, kategori_file').eq('customer_id', old_owner_id).execute()
        for d in (d_res.data or []):
            kat = (d.get('kategori_file') or '').strip()
            if kat.startswith('[') and ']' in kat:
                p_tag = kat[1:kat.index(']')].strip().lower()
                if p_tag == p_clean:
                    supabase.table('documents').update({"customer_id": new_owner_id}).eq('id', d['id']).execute()
    except Exception as e:
        print(f"Error transfer project documents owner: {e}")

def rename_project_references(old_name, new_name):
    """Pindahkan otomatis semua dokumen, riwayat meeting, dan foto saat nama proyek diubah"""
    if not supabase:
        return
    old_clean = (old_name or '').strip()
    new_clean = (new_name or '').strip()
    if not old_clean or not new_clean or old_clean == new_clean:
        return

    # 1. Pindahkan riwayat meeting & foto pada tabel meetings
    try:
        m_res = supabase.table('meetings').select('id, nama_projek').ilike('nama_projek', old_clean).execute()
        for m in (m_res.data or []):
            if (m.get('nama_projek') or '').strip().lower() == old_clean.lower():
                supabase.table('meetings').update({"nama_projek": new_clean}).eq('id', m['id']).execute()
    except Exception as e:
        print(f"Error rename meetings: {e}")

    # 2. Pindahkan folder proyek pada tabel documents (prefix [Nama Proyek] di kategori_file)
    try:
        d_res = supabase.table('documents').select('id, kategori_file').execute()
        for d in (d_res.data or []):
            kat = (d.get('kategori_file') or '').strip()
            if kat.startswith('[') and ']' in kat:
                end_idx = kat.index(']')
                p_tag = kat[1:end_idx].strip()
                if p_tag.lower() == old_clean.lower():
                    rest = kat[end_idx + 1:]
                    new_kat = f"[{new_clean}]{rest}"
                    supabase.table('documents').update({"kategori_file": new_kat}).eq('id', d['id']).execute()
    except Exception as e:
        print(f"Error rename documents: {e}")

def _rewrite_role_value_for_customer(val, old_pt, new_pt, old_pic, new_pic):
    """Perbarui teks pihak terlibat saat nama PT atau salah satu dari hingga 5 nama PIC berubah"""
    v = (val or '').strip()
    if not v or not old_pt:
        return v
    v_low = v.lower()
    old_pt_low = old_pt.lower()

    old_pics = [p.strip() for p in (old_pic or '').split('||')]
    new_pics = [p.strip() for p in (new_pic or '').split('||')]
    primary_new_pic = next((p for p in new_pics if p), 'PIC')

    # Kasus 1: Cocok persis "PT Lama"
    if v_low == old_pt_low:
        return f"{new_pt} ({primary_new_pic})"

    # Kasus 2: Cocok dengan salah satu dari 5 kontak "PT Lama (PIC ke-i Lama)"
    max_len = max(len(old_pics), len(new_pics))
    for i in range(max_len):
        op = old_pics[i] if i < len(old_pics) else ''
        np = new_pics[i] if i < len(new_pics) else ''
        if op and v_low == f"{old_pt} ({op})".lower():
            return f"{new_pt} ({np or primary_new_pic})"

    # Kasus 3: Cocok dengan fallback "PT Lama (PIC)"
    if v_low == f"{old_pt} (PIC)".lower():
        return f"{new_pt} ({primary_new_pic})"

    # Kasus 4: Nama PT berubah, dan value berbentuk "PT Lama (Nama Lain)"
    if old_pt != new_pt and v_low.startswith(old_pt_low + ' ('):
        suffix = v[len(old_pt):]
        return f"{new_pt}{suffix}"

    return v

def rename_customer_references(old_pt, new_pt, old_pic, new_pic):
    """Sinkronkan otomatis semua referensi saat nama PT atau nama PIC diubah"""
    if not supabase:
        return
    old_pt_c = (old_pt or '').strip()
    new_pt_c = (new_pt or '').strip()
    if old_pt_c == NO_OWNER_COMPANY or new_pt_c == NO_OWNER_COMPANY:
        return
    old_pic_c = (old_pic or '').strip()
    new_pic_c = (new_pic or '').strip()

    pt_changed = bool(old_pt_c and new_pt_c and old_pt_c != new_pt_c)
    pic_changed = bool(old_pt_c and old_pic_c != new_pic_c)
    if not pt_changed and not pic_changed:
        return

    # 1. Jika nama PT berubah, pindahkan riwayat meeting & foto umum ("PT Lama (Umum)" -> "PT Baru (Umum)")
    if pt_changed:
        old_umum = f"{old_pt_c} (Umum)"
        new_umum = f"{new_pt_c} (Umum)"
        try:
            m_res = supabase.table('meetings').select('id, nama_projek').ilike('nama_projek', old_umum).execute()
            for m in (m_res.data or []):
                if (m.get('nama_projek') or '').strip().lower() == old_umum.lower():
                    supabase.table('meetings').update({"nama_projek": new_umum}).eq('id', m['id']).execute()
        except Exception as e:
            print(f"Error rename customer umum meetings: {e}")

    # 2. Sinkronkan relasi Pihak Terlibat (status_projek & dibawa_oleh) di seluruh data customer
    try:
        all_c = supabase.table('customers').select('id, status_projek, dibawa_oleh').execute().data or []
        for row in all_c:
            raw_sp = row.get('status_projek') or ''
            changed = False
            new_proj_entries = []
            mediators_summary = []

            if raw_sp.strip():
                for entry in raw_sp.split('||'):
                    parts = entry.split('::')
                    if len(parts) > 2:
                        # Indeks peran: 2=beneficiary, 3=funder, 4=maincon, 5=mediator, 6=applicant, 7=investor, 9=kuasa, 10=penyewa, 11=subcon, 12=pemakaian_bersama
                        for r_idx in (2, 3, 4, 5, 6, 7, 9, 10, 11, 12):
                            if r_idx < len(parts) and parts[r_idx].strip():
                                vals = [x.strip() for x in parts[r_idx].split(';;') if x.strip()]
                                updated_vals = []
                                for v in vals:
                                    nv = _rewrite_role_value_for_customer(v, old_pt_c, new_pt_c, old_pic_c, new_pic_c)
                                    if nv != v:
                                        changed = True
                                    updated_vals.append(nv)
                                parts[r_idx] = ';;'.join(updated_vals)
                                if r_idx == 5:
                                    for mv in updated_vals:
                                        if mv and mv not in mediators_summary:
                                            mediators_summary.append(mv)
                        new_proj_entries.append('::'.join(parts))
                    else:
                        new_proj_entries.append(entry)

            update_fields = {}
            if changed:
                update_fields['status_projek'] = '||'.join(new_proj_entries)
                if mediators_summary:
                    update_fields['dibawa_oleh'] = ', '.join(mediators_summary)

            # Cek juga kolom legacy dibawa_oleh jika belum ikut diperbarui
            raw_med = row.get('dibawa_oleh') or ''
            if raw_med.strip() and 'dibawa_oleh' not in update_fields:
                med_parts = [x.strip() for x in raw_med.split(',')]
                new_med_parts = []
                med_changed = False
                for mp in med_parts:
                    nmp = _rewrite_role_value_for_customer(mp, old_pt_c, new_pt_c, old_pic_c, new_pic_c)
                    if nmp != mp:
                        med_changed = True
                    new_med_parts.append(nmp)
                if med_changed:
                    update_fields['dibawa_oleh'] = ', '.join(new_med_parts)

            if update_fields:
                supabase.table('customers').update(update_fields).eq('id', row['id']).execute()
    except Exception as e:
        print(f"Error rename customer role references: {e}")

def _split_role_vals(val_str):
    if not val_str:
        return []
    return [v.strip() for v in str(val_str).split(';;') if v.strip()]

def _escape_md(text):
    if not text:
        return ''
    return str(text).replace('*', '').replace('_', '').replace('`', '').replace('[', '(').replace(']', ')')

def build_daily_project_report_chunks():
    """Susun laporan harian seluruh proyek CRM untuk dikirim ke Telegram"""
    wib_now = datetime.now(timezone(timedelta(hours=7)))
    tgl_str = wib_now.strftime("%d %b %Y, %H:%M WIB")

    c_res = supabase.table('customers').select('*').order('updated_at', desc=True).execute()
    customers = c_res.data or []

    raw_items = []
    seq = 0
    for c in customers:
        raw_names = c.get('nama_projek') or ''
        if not raw_names.strip():
            continue
        names = [n.strip() for n in raw_names.split('||') if n.strip()]
        raw_statuses = (c.get('status_projek') or '').split('||')

        for i, name in enumerate(names):
            raw = raw_statuses[i].strip() if i < len(raw_statuses) else 'On Progress'
            parts = raw.split('::')
            is_legacy = len(parts) <= 2

            status = (parts[0] if len(parts) > 0 and parts[0] else 'On Progress').strip()
            if status.lower() not in ('follow up', 'followup', 'follow-up'):
                continue
            raw_terkini = '' if is_legacy else (parts[8].strip() if len(parts) > 8 else '')
            status_terkini = ''
            if raw_terkini:
                hist_entries = [h.strip() for h in raw_terkini.split(';;') if h.strip()]
                if hist_entries:
                    latest = hist_entries[0]
                    if '~~' in latest:
                        dt_part, txt_part = latest.split('~~', 1)
                        txt_clean = txt_part.replace('\\n', '\n').strip()
                        dt_clean = dt_part.strip()
                        status_terkini = f"{txt_clean} ({dt_clean})" if dt_clean else txt_clean
                    else:
                        status_terkini = latest.replace('\\n', '\n').strip()

            sort_val = 999999
            if not is_legacy and len(parts) > 13 and parts[13].strip().isdigit():
                sort_val = int(parts[13].strip())

            raw_items.append((sort_val, seq, name, status_terkini))
            seq += 1

    raw_items.sort(key=lambda x: (x[0], x[1]))
    items = []
    for idx_item, (_, _, name, status_terkini) in enumerate(raw_items, start=1):
        lines = [f"*{idx_item}. {_escape_md(name)}*"]
        lines.append(f"{_escape_md(status_terkini) if status_terkini else '-'}")
        items.append("\n".join(lines))

    header = f"📊 *Laporan Harian Proyek Follow Up — Cloud CRM*\n📅 {tgl_str}\nTotal Proyek Follow Up: *{len(items)}*\n\n"
    if not items:
        return [header + "Tidak ada proyek berstatus Follow Up saat ini."]

    chunks = []
    current = header
    for item in items:
        block = item + "\n\n"
        if len(current) + len(block) > 3800:
            chunks.append(current.strip())
            current = block
        else:
            current += block
    if current.strip():
        chunks.append(current.strip())
    return chunks

def send_daily_project_report():
    if not TELEGRAM_TOKEN:
        return {"ok": False, "error": "TELEGRAM_TOKEN belum diatur di Vercel Environment Variables."}
    chat_ids = [cid.strip() for cid in ALLOWED_TELEGRAM_IDS.split(',') if cid.strip()]
    if not chat_ids:
        return {"ok": False, "error": "ALLOWED_TELEGRAM_IDS belum diisi di Vercel Environment Variables."}

    chunks = build_daily_project_report_chunks()
    sent_count = 0
    for cid in chat_ids:
        for msg_text in chunks:
            send_telegram_message(cid, msg_text)
        sent_count += 1
    return {"ok": True, "sent_to": sent_count, "messages": len(chunks)}

@app.route('/', defaults={'path': ''}, methods=['GET', 'POST'])
@app.route('/<path:path>', methods=['GET', 'POST'])
def master_route(path):
    if not supabase: return jsonify({"error": "Database terputus"}), 500

    if request.method == 'GET':
        tipe = request.args.get('tipe', 'customer')
        projek = request.args.get('projek')
        projeks_param = request.args.get('projeks', '')
        customer_id = request.args.get('customer_id') 
        
        try:
            if tipe == 'daily_report':
                result = send_daily_project_report()
                return jsonify(result), (200 if result.get("ok") else 400)
            elif tipe == 'all_dokumen':
                res = supabase.table('documents').select('*').order('uploaded_at', desc=True).execute()
                return jsonify(res.data), 200
            elif tipe == 'all_meetings':
                res = supabase.table('meetings').select('*').order('tanggal', desc=True).order('jam', desc=True).execute()
                return jsonify(res.data), 200
            elif tipe == 'dokumen' and customer_id:
                related_projs = [p.strip().lower() for p in projeks_param.split('||') if p.strip()]
                if related_projs:
                    # Ambil dokumen milik customer_id ini ATAU dokumen yang ditandai proyek terkait
                    all_docs = supabase.table('documents').select('*').order('uploaded_at', desc=True).execute().data or []
                    filtered_docs = []
                    for d in all_docs:
                        if str(d.get('customer_id')) == str(customer_id):
                            filtered_docs.append(d)
                            continue
                        kat = (d.get('kategori_file') or '').strip()
                        if kat.startswith('[') and ']' in kat:
                            p_tag = kat[1:kat.index(']')].strip().lower()
                            if p_tag in related_projs:
                                filtered_docs.append(d)
                    return jsonify(filtered_docs), 200
                else:
                    res = supabase.table('documents').select('*').eq('customer_id', customer_id).order('uploaded_at', desc=True).execute()
                    return jsonify(res.data), 200
            elif tipe == 'meeting':
                if projek == '__ALL__' and customer_id:
                    projs = [p.strip() for p in projeks_param.split('||') if p.strip()]
                    if not projs:
                        c_res = supabase.table('customers').select('nama_projek, perusahaan').eq('id', customer_id).execute()
                        if c_res.data:
                            raw_projs = c_res.data[0].get('nama_projek') or ''
                            pt_name = c_res.data[0].get('perusahaan') or ''
                            projs = [p.strip() for p in raw_projs.split('||') if p.strip()]
                            if pt_name:
                                projs.append(f"{pt_name} (Umum)")
                    if projs:
                        res = supabase.table('meetings').select('*').in_('nama_projek', projs).order('tanggal', desc=True).order('jam', desc=True).execute()
                        return jsonify(res.data), 200
                    return jsonify([]), 200
                elif projek:
                    res = supabase.table('meetings').select('*').eq('nama_projek', projek).order('tanggal', desc=True).order('jam', desc=True).execute()
                    return jsonify(res.data), 200
                return jsonify([]), 200
            else:
                res = supabase.table('customers').select('*').order('updated_at', desc=True).execute()
                return jsonify(res.data), 200
        except Exception as e: 
            return jsonify({"error": str(e)}), 500

    elif request.method == 'POST':
        if request.is_json:
            data = request.get_json()
            if data and 'message' in data: return process_telegram_webhook(data)
            
            action = data.get('action')
            customer_id = data.get('id')
            
            # --- HAPUS CUSTOMER ---
            if action == 'delete':
                try:
                    supabase.table('customers').delete().eq('id', customer_id).execute()
                    return jsonify({"message": "Dihapus"}), 200
                except Exception as e: return jsonify({"error": str(e)}), 500

            # --- HAPUS FILE DOKUMEN (DATABASE + STORAGE) ---
            if action == 'delete_dokumen':
                doc_id = data.get('id')
                file_url = data.get('file_url', '')
                try:
                    remove_storage_files_from_urls([file_url])
                    supabase.table('documents').delete().eq('id', doc_id).execute()
                    return jsonify({"message": "Dokumen dihapus"}), 200
                except Exception as e: return jsonify({"error": str(e)}), 500

            # --- HAPUS RIWAYAT MEETING (DATABASE + SEMUA FOTO LAMPIRAN) ---
            if action == 'delete_meeting':
                meeting_id = data.get('id')
                try:
                    m_res = supabase.table('meetings').select('foto_url').eq('id', meeting_id).execute()
                    if m_res.data and m_res.data[0].get('foto_url'):
                        urls = [u.strip() for u in m_res.data[0]['foto_url'].split('||') if u.strip()]
                        remove_storage_files_from_urls(urls)
                    supabase.table('meetings').delete().eq('id', meeting_id).execute()
                    return jsonify({"message": "Riwayat meeting dihapus"}), 200
                except Exception as e: return jsonify({"error": str(e)}), 500

            # --- HAPUS SATU FOTO DARI GALERI (TANPA MENGHAPUS RIWAYAT MEETING) ---
            if action == 'delete_foto':
                meeting_id = data.get('meeting_id')
                photo_url = data.get('photo_url', '').strip()
                try:
                    remove_storage_files_from_urls([photo_url])
                    m_res = supabase.table('meetings').select('foto_url').eq('id', meeting_id).execute()
                    if m_res.data:
                        current_raw = m_res.data[0].get('foto_url') or ''
                        urls = [u.strip() for u in current_raw.split('||') if u.strip() and u.strip() != photo_url]
                        new_foto_url = '||'.join(urls) if urls else None
                        supabase.table('meetings').update({"foto_url": new_foto_url}).eq('id', meeting_id).execute()
                    return jsonify({"message": "Foto dihapus"}), 200
                except Exception as e: return jsonify({"error": str(e)}), 500

            # --- TAMBAH / PERBARUI PROYEK & PERAN (MENDUKUNG PEMILIK KOSONG & PINDAH PEMILIK) ---
            if action == 'upsert_project':
                owner_id = data.get('owner_id')
                old_owner_id = data.get('old_owner_id')
                old_proj_name = (data.get('old_nama_projek') or '').strip()
                proj_name = (data.get('nama_projek') or '').strip().replace('||', '/')
                status_entry = (data.get('status_entry') or '').strip()
                if not proj_name:
                    return jsonify({"error": "Nama proyek wajib diisi"}), 400
                try:
                    if not owner_id or str(owner_id).strip() in ('', NO_OWNER_COMPANY):
                        owner_id = get_or_create_no_owner_customer_id()
                        if not owner_id:
                            return jsonify({"error": "Gagal menyiapkan wadah proyek tanpa pemilik"}), 500

                    # Jika pindah pemilik proyek (misal dari kosong ke PT tertentu), hapus dari pemilik lama
                    if old_owner_id and str(old_owner_id) != str(owner_id):
                        old_res = supabase.table('customers').select('id, nama_projek, status_projek').eq('id', old_owner_id).execute()
                        if old_res.data:
                            old_row = old_res.data[0]
                            old_names = [p.strip() for p in (old_row.get('nama_projek') or '').split('||') if p.strip()]
                            old_statuses = [s.strip() for s in (old_row.get('status_projek') or '').split('||')]
                            while len(old_statuses) < len(old_names):
                                old_statuses.append('On Progress')
                            match_old = (old_proj_name or proj_name).lower()
                            kept_names, kept_statuses = [], []
                            for n_i, s_i in zip(old_names, old_statuses):
                                if n_i.lower() != match_old:
                                    kept_names.append(n_i)
                                    kept_statuses.append(s_i)
                            supabase.table('customers').update({
                                "nama_projek": '||'.join(kept_names),
                                "status_projek": '||'.join(kept_statuses)
                            }).eq('id', old_owner_id).execute()

                    c_res = supabase.table('customers').select('id, nama_projek, status_projek').eq('id', owner_id).execute()
                    if not c_res.data:
                        return jsonify({"error": "Customer tidak ditemukan"}), 404
                    c_row = c_res.data[0]
                    names = [p.strip() for p in (c_row.get('nama_projek') or '').split('||') if p.strip()]
                    statuses = [s.strip() for s in (c_row.get('status_projek') or '').split('||')]
                    while len(statuses) < len(names):
                        statuses.append('On Progress')

                    target_lookup = old_proj_name.lower() if (old_proj_name and (not old_owner_id or str(old_owner_id) == str(owner_id))) else proj_name.lower()
                    found_idx = -1
                    for idx, n in enumerate(names):
                        if n.lower() == target_lookup:
                            found_idx = idx
                            break

                    if found_idx >= 0:
                        names[found_idx] = proj_name
                        statuses[found_idx] = status_entry
                    else:
                        names.append(proj_name)
                        statuses.append(status_entry)

                    supabase.table('customers').update({
                        "nama_projek": '||'.join(names),
                        "status_projek": '||'.join(statuses)
                    }).eq('id', owner_id).execute()

                    # Sinkronkan dokumen & meeting jika nama proyek berubah atau pindah pemilik
                    if old_proj_name and old_proj_name.strip() != proj_name.strip():
                        rename_project_references(old_proj_name, proj_name)
                    if old_owner_id and str(old_owner_id) != str(owner_id):
                        transfer_project_documents_owner(old_owner_id, owner_id, proj_name)

                    return jsonify({"message": "Proyek diperbarui", "owner_id": owner_id}), 200
                except Exception as e:
                    return jsonify({"error": str(e)}), 500

            # --- SIMPAN URUTAN MANUAL (DRAG & DROP) PROYEK ---
            if action == 'reorder_projects':
                updates = data.get('updates') or []
                if not isinstance(updates, list):
                    return jsonify({"error": "Format updates tidak valid"}), 400
                try:
                    by_owner = {}
                    for item in updates:
                        oid = item.get('owner_id')
                        pname = (item.get('nama_projek') or '').strip()
                        sentry = (item.get('status_entry') or '').strip()
                        if oid and pname:
                            by_owner.setdefault(str(oid), []).append((pname, sentry))

                    for oid, proj_list in by_owner.items():
                        c_res = supabase.table('customers').select('id, nama_projek, status_projek').eq('id', oid).execute()
                        if not c_res.data:
                            continue
                        c_row = c_res.data[0]
                        names = [p.strip() for p in (c_row.get('nama_projek') or '').split('||') if p.strip()]
                        statuses = [s.strip() for s in (c_row.get('status_projek') or '').split('||')]
                        while len(statuses) < len(names):
                            statuses.append('On Progress')

                        changed = False
                        for pname, sentry in proj_list:
                            for idx, n in enumerate(names):
                                if n.lower() == pname.lower():
                                    statuses[idx] = sentry
                                    changed = True
                                    break
                        if changed:
                            supabase.table('customers').update({
                                "status_projek": '||'.join(statuses)
                            }).eq('id', oid).execute()

                    return jsonify({"message": "Urutan proyek disimpan"}), 200
                except Exception as e:
                    return jsonify({"error": str(e)}), 500

            # --- MINTA TIKET DIRECT UPLOAD KE SUPABASE (BYPASS LIMIT VERCEL) ---
            if action == 'get_upload_url':
                file_name = data.get('file_name', '').strip()
                if not file_name:
                    return jsonify({"error": "Nama file kosong"}), 400
                try:
                    res = supabase.storage.from_('documents').create_signed_upload_url(file_name)
                    signed_url = res.get('signed_url') or res.get('signedURL')
                    if signed_url and signed_url.startswith('/'):
                        signed_url = f"{SUPABASE_URL}/storage/v1{signed_url}"
                    public_url = f"{SUPABASE_URL}/storage/v1/object/public/documents/{file_name}"
                    return jsonify({"signed_url": signed_url, "public_url": public_url}), 200
                except Exception as e:
                    return jsonify({"error": str(e)}), 500

            perusahaan = data.get("perusahaan", "").strip()
            if perusahaan:
                existing = supabase.table('customers').select('id').ilike('perusahaan', perusahaan).execute()
                if existing.data:
                    if not customer_id or str(existing.data[0]['id']) != str(customer_id):
                        return jsonify({"error": f"Nama perusahaan '{perusahaan}' sudah terdaftar di sistem!"}), 400

            try:
                payload = {
                    "perusahaan": perusahaan, "nama_customer": data.get("nama_customer"),
                    "no_telepon": data.get("no_telepon"), "alamat": data.get("alamat"),
                    "posisi": data.get("posisi"), "nama_projek": data.get("nama_projek"),
                    "status_projek": data.get("status_projek"), "dibawa_oleh": data.get("dibawa_oleh"),
                    "status_kerjasama": "Aktif"
                }
                if customer_id:
                    old_pt, old_pic = '', ''
                    try:
                        prev_res = supabase.table('customers').select('perusahaan, nama_customer').eq('id', customer_id).execute()
                        if prev_res.data:
                            old_pt = (prev_res.data[0].get('perusahaan') or '').strip()
                            old_pic = (prev_res.data[0].get('nama_customer') or '').strip()
                    except Exception:
                        pass

                    supabase.table('customers').update(payload).eq('id', customer_id).execute()

                    renamed_list = data.get("renamed_projects") or []
                    for item in renamed_list:
                        if isinstance(item, dict):
                            rename_project_references(item.get("old"), item.get("new"))

                    rename_customer_references(old_pt, perusahaan, old_pic, data.get("nama_customer"))
                else:
                    supabase.table('customers').insert(payload).execute()
                return jsonify({"message": "Berhasil!"}), 201
            except Exception as e: return jsonify({"error": str(e)}), 500
        
        else:
            action = request.form.get('action', 'meeting')
            projek = request.form.get('nama_projek', 'Umum')
            customer_id = request.form.get('customer_id')
            timestamp = int(datetime.now().timestamp())
            
            if action == 'dokumen' and customer_id:
                doc_id = request.form.get('id')
                nama_file = request.form.get('nama_file')
                kategori_raw = request.form.get('kategori_file', 'Umum')
                
                if projek and not kategori_raw.startswith('['):
                    kategori_file = f"[{projek}] {kategori_raw}"
                else:
                    kategori_file = kategori_raw

                file = request.files.get('file')
                file_url = request.form.get('file_url_lama') 
                
                if file and file.filename:
                    safe_name = file.filename.replace(' ', '_')
                    file_name = f"doc_{customer_id}_{timestamp}_{safe_name}"
                    file_bytes = file.read()
                    try:
                        supabase.storage.from_('documents').upload(file_name, file_bytes, {"content-type": file.content_type})
                        file_url = f"{SUPABASE_URL}/storage/v1/object/public/documents/{file_name}"
                    except Exception:
                        file_url = f"{SUPABASE_URL}/storage/v1/object/public/documents/{file_name}"
                
                try:
                    if doc_id: supabase.table('documents').update({"nama_file": nama_file, "kategori_file": kategori_file, "file_url": file_url}).eq('id', doc_id).execute()
                    else: supabase.table('documents').insert({"customer_id": customer_id, "nama_file": nama_file, "kategori_file": kategori_file, "file_url": file_url}).execute()
                    return jsonify({"status": "ok"}), 201
                except Exception as e: return jsonify({"error": str(e)}), 500
                
            elif projek:
                meeting_id = request.form.get('id')
                tanggal = request.form.get('tanggal')
                jam = request.form.get('jam')
                judul = request.form.get('judul')
                mom = request.form.get('mom')
                foto = request.files.get('foto')
                foto_url = request.form.get('foto_url_direct') or None
                
                if foto and foto.filename:
                    safe_proj = projek.replace(' ', '_')
                    safe_foto = foto.filename.replace(' ', '_')
                    file_name = f"{safe_proj}_{timestamp}_{safe_foto}"
                    file_bytes = foto.read()
                    try:
                        supabase.storage.from_('documents').upload(file_name, file_bytes, {"content-type": foto.content_type})
                        uploaded_url = f"{SUPABASE_URL}/storage/v1/object/public/documents/{file_name}"
                        foto_url = f"{foto_url}||{uploaded_url}" if foto_url else uploaded_url
                    except Exception:
                        uploaded_url = f"{SUPABASE_URL}/storage/v1/object/public/documents/{file_name}"
                        foto_url = f"{foto_url}||{uploaded_url}" if foto_url else uploaded_url
                
                try:
                    data_payload = {"nama_projek": projek, "tanggal": tanggal, "jam": jam, "judul": judul, "mom": mom}
                    if foto_url: data_payload["foto_url"] = foto_url
                        
                    if meeting_id: supabase.table('meetings').update(data_payload).eq('id', meeting_id).execute()
                    else: supabase.table('meetings').insert(data_payload).execute()
                    return jsonify({"status": "ok"}), 201
                except Exception as e: return jsonify({"error": str(e)}), 500

        return jsonify({"error": "Permintaan tidak valid"}), 400

def get_telegram_file_bytes(file_id):
    try:
        res = requests.get(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getFile?file_id={file_id}").json()
        if res.get("ok"):
            file_path = res["result"]["file_path"]
            return requests.get(f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/{file_path}").content
    except Exception as e: print(f"Gagal unduh suara: {e}")
    return None

def process_telegram_webhook(data):
    if not data or 'message' not in data: return jsonify({"status": "ok"}), 200
    msg = data['message']
    chat_id = msg['chat']['id']
    text_message = msg.get('text', '')
    voice = msg.get('voice')
    
    if text_message == '/start':
        send_telegram_message(chat_id, "Halo! Asisten Pintar CRM siap membantu.")
        return jsonify({"status": "ok"}), 200
        
    if not ai_client: return jsonify({"status": "ok"}), 200

    try:
        wib_now = datetime.now(timezone(timedelta(hours=7)))
        waktu_sekarang = wib_now.strftime("%Y-%m-%d %H:%M (%A)")

        cust_data, meet_data, doc_data = "[]", "[]", "[]"
        if supabase:
            c_res = supabase.table('customers').select('id, perusahaan, nama_customer, posisi, no_telepon, nama_projek, status_projek').execute()
            m_res = supabase.table('meetings').select('nama_projek, tanggal, jam, judul, mom').order('tanggal', desc=True).limit(30).execute()
            d_res = supabase.table('documents').select('customer_id, nama_file, kategori_file, file_url').execute()
            if c_res.data: cust_data = json.dumps(c_res.data)
            if m_res.data: meet_data = json.dumps(m_res.data)
            if d_res.data: doc_data = json.dumps(d_res.data)

        system_instruction = f"""
Kamu adalah Asisten AI Cloud CRM. Waktu sekarang (WIB): {waktu_sekarang}
Data Pelanggan & Proyek: {cust_data}
Riwayat Meeting: {meet_data}
Data Dokumen: {doc_data}

Pilih salah satu format JSON murni berikut (tanpa ```json):
1. Tanya jawab biasa: {{"action": "chat", "reply": "Jawaban"}}
2. Buat jadwal/progress: {{"action": "create_meeting", "nama_projek": "Nama Projek spesifik", "perusahaan": "Nama PT", "tanggal": "YYYY-MM-DD", "jam": "HH:MM", "judul": "Judul", "mom": "Catatan", "reply": "Konfirmasi"}}
3. Tambah pelanggan: {{"action": "add_customer", "perusahaan": "Nama PT", "nama_customer": "Nama Kontak", "posisi": "Jabatan", "no_telepon": "No HP", "alamat": "Alamat", "nama_projek": "Nama Projek", "status_projek": "On Progress", "reply": "Konfirmasi"}}
"""

        contents = [system_instruction]
        if voice:
            send_telegram_message(chat_id, "🎧 _Mendengarkan Voice Note..._")
            audio_bytes = get_telegram_file_bytes(voice['file_id'])
            if audio_bytes:
                contents.append(types.Part.from_bytes(data=audio_bytes, mime_type="audio/ogg"))
                contents.append("Jalankan perintah suara ini sesuai instruksi JSON.")
            else:
                send_telegram_message(chat_id, "Gagal mengunduh suara.")
                return jsonify({"status": "ok"}), 200
        else:
            contents.append(f"Pesan pengguna: '{text_message}'")

        response = ai_client.models.generate_content(model='gemini-3.8-flash', contents=contents)
        raw_text = response.text.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        
        result = json.loads(raw_text)
        action = result.get("action", "chat")
        reply_msg = result.get("reply", "Sudah diproses.")

        if action == "create_meeting" and supabase:
            projek = result.get("nama_projek")
            tgl = result.get("tanggal") or wib_now.strftime("%Y-%m-%d")
            jam = result.get("jam") or "10:00"
            judul = result.get("judul") or "Meeting"
            mom = result.get("mom") or ""
            
            supabase.table('meetings').insert({"nama_projek": projek, "tanggal": tgl, "jam": jam, "judul": judul, "mom": mom}).execute()

            start_str = tgl.replace('-', '') + 'T' + jam.replace(':', '') + '00'
            gcal_params = urllib.parse.urlencode({"action": "TEMPLATE", "text": f"{judul} - {projek}", "dates": f"{start_str}/{start_str}", "details": f"Meeting Proyek: {projek}\nCatatan: {mom}"})
            gcal_url = f"https://calendar.google.com/calendar/render?{gcal_params}"
            reply_msg += f"\n\n📌 *Tersimpan:*\n• Proyek: {projek}\n• Waktu: {tgl} {jam}\n📅 [Simpan ke Google Calendar]({gcal_url})"

        elif action == "add_customer" and supabase:
            pt = result.get("perusahaan", "").strip()
            existing = supabase.table('customers').select('id').ilike('perusahaan', pt).execute()
            if existing.data: reply_msg = f"⚠️ Perusahaan *{pt}* sudah terdaftar!"
            else:
                supabase.table('customers').insert({
                    "perusahaan": pt, "nama_customer": result.get("nama_customer", "-"), "posisi": result.get("posisi", "-"),
                    "no_telepon": result.get("no_telepon", "-"), "alamat": result.get("alamat", "-"),
                    "nama_projek": result.get("nama_projek", "Proyek Baru"), "status_projek": result.get("status_projek", "On Progress"), "status_kerjasama": "Aktif"
                }).execute()

        send_telegram_message(chat_id, reply_msg)
    except Exception as e:
        send_telegram_message(chat_id, f"Kendala memproses perintah: {e}")
    return jsonify({"status": "ok"}), 200

def send_telegram_message(chat_id, text):
    if TELEGRAM_TOKEN: 
        requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage", json={"chat_id": chat_id, "text": text, "parse_mode": "Markdown"})

if __name__ == '__main__':
    app.run(debug=True)
