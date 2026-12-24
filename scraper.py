import os
import json
import asyncio
import sqlite3
import smtplib
import re
import random
import functools
import html
from datetime import datetime, timezone, timedelta
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from playwright.async_api import async_playwright
from playwright_stealth import Stealth
from bs4 import BeautifulSoup
import gspread
from google.oauth2.service_account import Credentials

# 即時輸出終端機日誌至 GitHub Actions
print = functools.partial(print, flush=True)

# 定義台灣時區 (UTC+8)
TAIWAN_TZ = timezone(timedelta(hours=8))

def get_taiwan_now():
    return datetime.now(TAIWAN_TZ)

def get_taiwan_now_str(fmt="%Y-%m-%d %H:%M:%S"):
    return get_taiwan_now().strftime(fmt)

DB_FILE = "videos.db"
RECIPIENT_EMAIL = os.getenv("RECIPIENT_EMAIL", "edgedge0603@gmail.com")
SENDER_EMAIL = os.getenv("SENDER_EMAIL")
SENDER_PASSWORD = os.getenv("SENDER_PASSWORD")

def init_db():
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS videos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            cover_url TEXT,
            tags TEXT,
            actress TEXT,
            video_url TEXT UNIQUE,
            release_date TEXT,
            created_at TEXT
        )
    """)
    cursor.execute("PRAGMA table_info(videos)")
    columns = [col[1] for col in cursor.fetchall()]
    if "actress" not in columns:
        cursor.execute("ALTER TABLE videos ADD COLUMN actress TEXT")
    if "release_date" not in columns:
        cursor.execute("ALTER TABLE videos ADD COLUMN release_date TEXT")

    cursor.execute("""
        DELETE FROM videos
        WHERE video_url LIKE '%/genres/%'
           OR video_url LIKE '%/tags/%'
           OR video_url LIKE '%/actresses/%'
           OR video_url = 'https://missav.ws/chinese-subtitle'
           OR video_url = 'https://missav.ws/dm278/chinese-subtitle'
           OR title = '未知標題'
           OR title = ''
    """)
    conn.commit()
    conn.close()

def save_video(title, cover_url, tags, actress, video_url, release_date="", custom_created_at=None):
    """
    儲存影片至資料庫：
    - 若為「符合條件的新影片」：寫入最新台灣時間，回傳 True（列入新收錄優先區）
    - 若為「已收錄過的舊影片」：僅補齊缺漏欄位並保留原收錄時間，回傳 False
    """
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    clean_title = re.sub(r"\s+", " ", title).strip()
    tw_now = custom_created_at or get_taiwan_now_str()
    try:
        cursor.execute("SELECT id FROM videos WHERE video_url = ?", (video_url,))
        existing = cursor.fetchone()
        if existing is None:
            cursor.execute("""
                INSERT INTO videos (title, cover_url, tags, actress, video_url, release_date, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (clean_title, cover_url, tags, actress, video_url, release_date, tw_now))
            conn.commit()
            return True

        cursor.execute("""
            UPDATE videos SET
                title = ?,
                cover_url = CASE WHEN ? != '' THEN ? ELSE cover_url END,
                tags = CASE WHEN ? != '' AND ? != '一般' THEN ? ELSE tags END,
                actress = CASE WHEN ? != '' AND ? != '未知' THEN ? ELSE actress END,
                release_date = CASE WHEN ? != '' THEN ? ELSE release_date END
            WHERE video_url = ?
        """, (
            clean_title,
            cover_url, cover_url,
            tags, tags, tags,
            actress, actress, actress,
            release_date, release_date,
            video_url
        ))
        conn.commit()
        return False
    finally:
        conn.close()

def get_all_videos():
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute("""
        SELECT id, title, cover_url, tags, actress, video_url, COALESCE(release_date, ''), created_at
        FROM videos
        ORDER BY created_at DESC, id DESC
    """)
    rows = cursor.fetchall()
    conn.close()
    return rows

def sync_to_google_sheet(new_videos):
    """智慧同步：自動新增遺漏影片，並更新已存在但資訊不完整的舊列"""
    creds_json = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
    sheet_id = os.getenv("GOOGLE_SHEET_ID")

    if not creds_json or not sheet_id:
        print("⚠️ 未設定 Google 試算表相關 Secrets，跳過試算表同步。")
        return

    try:
        scope = ["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"]
        creds_dict = json.loads(creds_json)
        creds = Credentials.from_service_account_info(creds_dict, scopes=scope)
        client = gspread.authorize(creds)

        sheet = client.open_by_key(sheet_id).sheet1
        existing_rows = sheet.get_all_values()

        if not existing_rows:
            sheet.append_row(["標題", "女優", "標籤", "發布日期(台灣時間)", "影片連結", "封面圖片", "爬取時間(台灣時間)"])
            url_to_row_idx = {}
            current_row_index = 2
        else:
            url_to_row_idx = {}
            for idx, row in enumerate(existing_rows[1:], start=2):
                for col in row:
                    if str(col).startswith("http") and ("missav" in col or "jable" in col):
                        url_to_row_idx[col.strip()] = (idx, row)
                        break
            current_row_index = len(existing_rows) + 1

        all_videos = get_all_videos()
        added_count = 0
        updated_count = 0

        for v in all_videos:
            _, title, cover_url, tags, actress, video_url, release_date, created_at = v
            image_formula = f'=IMAGE("{cover_url}")' if cover_url else ""
            row_payload = [
                title, actress or "未知", tags or "", release_date or "未知", video_url, image_formula, created_at
            ]

            if video_url not in url_to_row_idx:
                sheet.append_row(row_payload, value_input_option="USER_ENTERED")
                try:
                    sheet.format(f"F{current_row_index}", {"textFormat": {"fontSize": 10}})
                    sheet.update_row_height(current_row_index, 120)
                except Exception:
                    pass
                current_row_index += 1
                added_count += 1
            else:
                row_idx, old_row = url_to_row_idx[video_url]
                old_actress = old_row[1] if len(old_row) > 1 else ""
                old_tags = old_row[2] if len(old_row) > 2 else ""
                if (old_actress in ["", "未知"] and actress not in ["", "未知"]) or (tags and old_tags != tags):
                    sheet.update(f"A{row_idx}:G{row_idx}", [row_payload], value_input_option="USER_ENTERED")
                    updated_count += 1

        print(f"✅ Google 試算表同步完成：新增 {added_count} 筆、更新 {updated_count} 筆！")
    except Exception as e:
        print(f"❌ 同步 Google 試算表失敗: {e}")

def generate_index_html():
    videos = get_all_videos()
    all_actresses = set()
    all_tags_set = set()
    cards_html = ""
    now_tw = get_taiwan_now()
    current_build_time = now_tw.strftime("%Y-%m-%d %H:%M:%S")

    def check_is_new(created_at_str):
        if not created_at_str:
            return False
        try:
            crawled_dt = datetime.strptime(created_at_str[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=TAIWAN_TZ)
            return (now_tw - crawled_dt).total_seconds() <= 86400
        except Exception:
            return False

    # 雙層排序：1. 新收錄優先 -> 2. 上架時間由新到舊（未知排最後） -> 3. 收錄時間由新到舊
    def video_sort_key(v):
        vid_id, _, _, _, _, _, release_date, created_at = v
        is_new_flag = 1 if check_is_new(created_at) else 0
        rel_clean = (release_date or "").strip()
        rel_sort_val = rel_clean if (rel_clean and rel_clean != "未知") else "0000-00-00"
        return (is_new_flag, rel_sort_val, created_at or "", vid_id)

    for v in sorted(videos, key=video_sort_key, reverse=True):
        _, title, cover_url, tags, actress, video_url, release_date, created_at = v
        actress_display = actress.strip() if actress and actress.strip() else "未知/多人"
        if actress:
            for act in actress.split(","):
                cleaned_act = act.strip()
                if cleaned_act and cleaned_act != "未知":
                    all_actresses.add(cleaned_act)
        if tags:
            for t in tags.split(","):
                cleaned_tag = t.strip()
                if cleaned_tag and cleaned_tag != "一般":
                    all_tags_set.add(cleaned_tag)

        crawled_full = created_at or ""
        release_date_str = release_date.strip() if release_date and release_date.strip() else "未知"
        cover_img = cover_url or "https://via.placeholder.com/300x180?text=No+Cover"
        is_recent_new = check_is_new(crawled_full)
        new_badge_html = '<span class="new-badge">🆕 新收錄</span>' if is_recent_new else ""

        safe_title_attr = html.escape(title.lower(), quote=True)
        safe_title_text = html.escape(title)
        safe_actress_attr = html.escape(actress_display.lower(), quote=True)
        safe_actress_text = html.escape(actress_display)
        safe_tags_attr = html.escape((tags or "").lower(), quote=True)
        safe_tags_text = html.escape(tags or "無標籤")

        cards_html += f"""
        <div class="card{' card-new' if is_recent_new else ''}" data-is-new="{1 if is_recent_new else 0}" data-title="{safe_title_attr}" data-actress="{safe_actress_attr}" data-tags="{safe_tags_attr}" data-release="{release_date_str}" data-crawled="{crawled_full}">
            <div class="img-wrapper">
                {new_badge_html}
                <img src="{cover_img}" alt="封面" loading="lazy" referrerpolicy="no-referrer">
            </div>
            <div class="card-body">
                <div class="title" title="{safe_title_attr}">{safe_title_text}</div>
                <div class="meta-row">
                    <span class="badge actress-badge">👩 {safe_actress_text}</span>
                    <span class="date" title="影片上架/發行日期 (台灣時間)">📅 {release_date_str}</span>
                </div>
                <div class="crawled-time">🕒 收錄時間 (台灣): {crawled_full}</div>
                <div class="tags" title="{safe_tags_attr}">🏷️ {safe_tags_text}</div>
                <div class="footer">
                    <a href="{video_url}" target="_blank" class="btn">前往觀看</a>
                </div>
            </div>
        </div>
        """

    actress_options = "".join([
        f'<option value="{html.escape(act.lower(), quote=True)}">{html.escape(act)}</option>'
        for act in sorted(all_actresses)
    ])
    checkboxes_html = "".join([
        f'<label class="checkbox-label"><input type="checkbox" name="keyword" value="{html.escape(tag, quote=True)}"> {html.escape(tag)}</label>'
        for tag in sorted(all_tags_set)
    ]) or '<span style="color:#94a3b8;font-size:0.85rem;">尚無標籤資料</span>'

    html_content = f"""<!DOCTYPE html>
<html lang="zh-TW">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta http-equiv="Cache-Control" content="no-cache, no-store, must-revalidate">
    <meta http-equiv="Pragma" content="no-cache">
    <meta http-equiv="Expires" content="0">
    <title>Jable & MissAv 影片自動典藏庫 - 台灣時間 (UTC+8)</title>
    <style>
        * {{ box-sizing: border-box; margin: 0; padding: 0; }}
        body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #0b0f19; color: #f8fafc; padding: 24px 16px; }}
        .header {{ text-align: center; margin-bottom: 24px; }}
        .header h1 {{ font-size: 1.8rem; color: #38bdf8; margin-bottom: 6px; }}
        .header p {{ color: #94a3b8; font-size: 0.9rem; }}
        .build-time {{ font-size: 0.85rem; color: #38bdf8; margin-top: 6px; font-weight: 500; }}
        .filter-panel {{ max-width: 1400px; margin: 0 auto 28px; background: #1e293b; padding: 18px; border-radius: 12px; display: flex; flex-direction: column; gap: 14px; }}
        .filter-row {{ display: flex; flex-wrap: wrap; gap: 14px; align-items: center; justify-content: space-between; }}
        .filter-item {{ display: flex; align-items: center; gap: 8px; }}
        .filter-item label {{ font-size: 0.85rem; color: #94a3b8; white-space: nowrap; }}
        .filter-item select, .search-box {{ background: #0f172a; border: 1px solid #334155; color: #f1f5f9; padding: 8px 12px; border-radius: 6px; font-size: 0.85rem; outline: none; }}
        .search-box {{ width: 280px; }}
        .checkbox-container {{ display: flex; flex-wrap: wrap; gap: 10px; background: #0f172a; padding: 10px 14px; border-radius: 6px; border: 1px solid #334155; max-height: 140px; overflow-y: auto; flex: 1; }}
        .checkbox-label {{ font-size: 0.85rem; color: #cbd5e1; display: flex; align-items: center; gap: 4px; cursor: pointer; }}
        .reset-btn {{ background: #475569; color: #fff; border: none; padding: 8px 16px; border-radius: 6px; cursor: pointer; font-size: 0.85rem; }}
        .reset-btn:hover {{ background: #64748b; }}
        .grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 20px; max-width: 1400px; margin: 0 auto; }}
        .card {{ background: #1e293b; border-radius: 12px; overflow: hidden; display: flex; flex-direction: column; border: 1px solid transparent; transition: transform 0.2s; }}
        .card:hover {{ transform: translateY(-4px); }}
        .card-new {{ border-color: #38bdf8; box-shadow: 0 0 12px rgba(56, 189, 248, 0.25); }}
        .img-wrapper {{ position: relative; width: 100%; height: 180px; background: #334155; }}
        .img-wrapper img {{ width: 100%; height: 100%; object-fit: cover; }}
        .new-badge {{ position: absolute; top: 8px; left: 8px; background: #ef4444; color: #fff; font-size: 0.72rem; font-weight: 700; padding: 3px 8px; border-radius: 4px; }}
        .card-body {{ padding: 14px; display: flex; flex-direction: column; gap: 8px; flex: 1; }}
        .title {{ font-size: 0.95rem; font-weight: 600; line-height: 1.4; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }}
        .meta-row {{ display: flex; justify-content: space-between; align-items: center; font-size: 0.75rem; }}
        .actress-badge {{ background: #0284c7; color: #fff; padding: 2px 8px; border-radius: 4px; max-width: 60%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
        .date {{ color: #94a3b8; }}
        .crawled-time {{ font-size: 0.72rem; color: #64748b; }}
        .tags {{ font-size: 0.75rem; color: #94a3b8; background: #0f172a; padding: 4px 8px; border-radius: 4px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
        .footer {{ display: flex; justify-content: flex-end; margin-top: auto; }}
        .btn {{ background: #0284c7; color: #fff; text-decoration: none; padding: 6px 14px; border-radius: 6px; font-size: 0.85rem; }}
        .btn:hover {{ background: #0369a1; }}
        .empty-msg {{ text-align: center; grid-column: 1 / -1; color: #94a3b8; padding: 40px; display: none; }}
    </style>
</head>
<body>
    <div class="header">
        <h1>Jable & MissAv 影片自動典藏庫</h1>
        <p>目前庫存 <span id="total-count">{len(videos)}</span> 部影片 | 篩選顯示 <span id="visible-count">{len(videos)}</span> 部</p>
        <div class="build-time">🕒 最後更新時間 (台灣時間): {current_build_time}</div>
    </div>
    <div class="filter-panel">
        <div class="filter-row">
            <div class="filter-item">
                <label for="search-input">🔍 番號/片名搜尋:</label>
                <input type="text" id="search-input" class="search-box" placeholder="輸入番號、片名或女優 (例: IPZZ-963)">
            </div>
            <button class="reset-btn" onclick="resetFilters()">重設條件</button>
        </div>
        <div class="filter-row">
            <div class="checkbox-container">{checkboxes_html}</div>
        </div>
        <div class="filter-row">
            <div class="filter-item">
                <label for="actress-select">女優篩選:</label>
                <select id="actress-select"><option value="">全部女優</option>{actress_options}</select>
            </div>
            <div class="filter-item">
                <label for="sort-select">排序方式:</label>
                <select id="sort-select">
                    <option value="new-release-desc" selected>新收錄優先 → 上架時間由新到舊 (預設)</option>
                    <option value="crawled-desc">收錄時間：最新 → 最舊</option>
                    <option value="crawled-asc">收錄時間：最舊 → 最新</option>
                    <option value="release-desc">影片上架：最新 → 最舊</option>
                    <option value="release-asc">影片上架：最舊 → 最新</option>
                </select>
            </div>
        </div>
    </div>
    <div class="grid" id="video-grid">
        {cards_html}
        <div class="empty-msg" id="empty-msg">查無符合條件的影片</div>
    </div>
    <script>
        const searchInput = document.getElementById('search-input');
        const keywordCheckboxes = document.querySelectorAll('input[name="keyword"]');
        const actressSelect = document.getElementById('actress-select');
        const sortSelect = document.getElementById('sort-select');
        const visibleCountSpan = document.getElementById('visible-count');
        const emptyMsg = document.getElementById('empty-msg');
        const grid = document.getElementById('video-grid');
        const cards = Array.from(document.querySelectorAll('.card'));

        function applyFilter() {{
            const query = searchInput.value.trim().toLowerCase();
            const selectedKeywords = Array.from(keywordCheckboxes).filter(cb => cb.checked).map(cb => cb.value.toLowerCase());
            const actressVal = actressSelect.value.trim().toLowerCase();
            let visible = 0;
            cards.forEach(card => {{
                const title = card.dataset.title || '';
                const actress = card.dataset.actress || '';
                const tags = card.dataset.tags || '';
                const ok = (!query || title.includes(query) || actress.includes(query))
                    && (selectedKeywords.length === 0 || selectedKeywords.some(kw => tags.includes(kw)))
                    && (!actressVal || actress.includes(actressVal));
                card.style.display = ok ? 'flex' : 'none';
                if (ok) visible++;
            }});
            visibleCountSpan.textContent = visible;
            emptyMsg.style.display = visible === 0 ? 'block' : 'none';
        }}

        function applySort() {{
            const mode = sortSelect.value;
            const sorted = cards.slice().sort((a, b) => {{
                const isNewA = Number(a.dataset.isNew || 0), isNewB = Number(b.dataset.isNew || 0);
                const cA = a.dataset.crawled || '', cB = b.dataset.crawled || '';
                const rA = a.dataset.release || '', rB = b.dataset.release || '';
                const vA = (rA && rA !== '未知') ? rA : '0000-00-00';
                const vB = (rB && rB !== '未知') ? rB : '0000-00-00';
                if (mode === 'new-release-desc') return (isNewB - isNew
