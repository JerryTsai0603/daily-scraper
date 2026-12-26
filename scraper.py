import os
import sys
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

# 必要條件：雙平台皆必須具備「中文」關鍵字（再搭配下方任一目標關鍵字）
REQUIRED_CHINESE_KEYWORDS = ["中文", "中文字幕"]
REQUIRED_CHINESE_SLUGS = ["chinese-subtitle"]

# 雙平台共通目標關鍵字設定（絲襪 / 黑絲 / 腳交 / OL / 戀足）
TARGET_SUBSTR_KEYWORDS = [
    "絲襪", "丝袜", "黑絲", "黑丝",
    "腳交", "脚交", "足交", "戀足", "恋足",
    "pantyhose", "footjob", "foot-fetish",
]
# 短英文關鍵字改用英數邊界比對，避免誤判（例如 school 不會誤中 ol）
TARGET_WORD_PATTERNS = [
    re.compile(r"(?<![a-z0-9])ol(?![a-z0-9])"),
    re.compile(r"(?<![a-z0-9])feet(?![a-z0-9])"),
]

JABLE_TARGET_PATHS = [
    "/tags/pantyhose/",
    "/tags/black-pantyhose/",
    "/tags/footjob/",
    "/tags/ol/",
    "/tags/feet/",
    "/tags/foot-fetish/",
]

MISSAV_TARGET_SLUGS = [
    "/pantyhose",
    "/black-pantyhose",
    "/footjob",
    "/ol",
    "/feet",
    "/foot-fetish",
]

def has_chinese_keyword(text, hrefs=None, title=""):
    """檢查是否具備必要條件「中文」（標籤、標題或連結路徑）"""
    combined = f"{text or ''} {title or ''}".lower()
    if any(kw in combined for kw in REQUIRED_CHINESE_KEYWORDS):
        return True
    if hrefs:
        for h in hrefs:
            h_lower = (h or "").lower()
            if any(slug in h_lower for slug in REQUIRED_CHINESE_SLUGS):
                return True
    return False

def matches_target_keywords(text, hrefs=None, target_slugs=None):
    """比對標籤文字或連結路徑是否命中目標關鍵字"""
    text_lower = (text or "").lower()
    if any(kw in text_lower for kw in TARGET_SUBSTR_KEYWORDS):
        return True
    if any(pat.search(text_lower) for pat in TARGET_WORD_PATTERNS):
        return True
    if hrefs and target_slugs:
        for h in hrefs:
            h_lower = (h or "").lower()
            if any(slug in h_lower for slug in target_slugs):
                return True
    return False

def matches_all_conditions(text, hrefs=None, target_slugs=None, title=""):
    """嚴格雙條件 (AND)：必須同時具備「中文」且命中至少一個目標關鍵字"""
    return (
        has_chinese_keyword(text, hrefs=hrefs, title=title)
        and matches_target_keywords(text, hrefs=hrefs, target_slugs=target_slugs)
    )

def item_matches_current_rules(item):
    """
    依目前最新的爬蟲關鍵字與平台規則，判斷合併後的影片是否應顯示於 index.html。
    （videos.db 仍完整保留歷史庫存，日後若調整關鍵字規則會自動重新篩選顯示）
    """
    tags_text = ", ".join(item["tags_list"])
    return matches_all_conditions(tags_text, title=item.get("title", ""))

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
           OR video_url = 'https://missav.ws/dm635/release'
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

def detect_source(video_url):
    url_lower = (video_url or "").lower()
    if "jable.tv" in url_lower:
        return "jable", "Jable"
    if "missav" in url_lower:
        return "missav", "MissAv"
    return "other", "其他"

def extract_video_code(title, video_url):
    """擷取標準番號（如 MIKR-139、IPZZ-963）作為合併判定依據"""
    pattern = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{2,6}-\d{2,5})(?![A-Za-z0-9])")
    m = pattern.search(title or "")
    if m:
        return m.group(1).upper()
    m = pattern.search(video_url or "")
    if m:
        return m.group(1).upper()
    return (video_url or "").strip().lower()

def merge_videos_by_code(raw_videos):
    """將相同番號的跨站影片合併成同一張卡片資料"""
    grouped = {}
    for v in raw_videos:
        vid_id, title, cover_url, tags, actress, video_url, release_date, created_at = v
        code_key = extract_video_code(title, video_url)
        source_key, source_label = detect_source(video_url)

        if code_key not in grouped:
            grouped[code_key] = {
                "max_id": vid_id,
                "title": title,
                "cover_url": cover_url or "",
                "tags_list": [],
                "actress": (actress or "").strip(),
                "release_date": (release_date or "").strip(),
                "created_at": created_at or "",
                "sources": {},  # {source_key: (source_label, video_url)}
            }

        item = grouped[code_key]
        item["max_id"] = max(item["max_id"], vid_id)
        if source_key not in item["sources"]:
            item["sources"][source_key] = (source_label, video_url)

        if not item["cover_url"] and cover_url:
            item["cover_url"] = cover_url

        # 優先保留較完整的女優名稱
        cur_act = item["actress"]
        new_act = (actress or "").strip()
        if (not cur_act or cur_act == "未知") and new_act and new_act != "未知":
            item["actress"] = new_act

        # 優先保留有效的上架日期
        cur_rel = item["release_date"]
        new_rel = (release_date or "").strip()
        if (not cur_rel or cur_rel == "未知") and new_rel and new_rel != "未知":
            item["release_date"] = new_rel

        # 保留最新的收錄時間
        if (created_at or "") > item["created_at"]:
            item["created_at"] = created_at or ""

        # 合併兩站標籤並去重
        if tags:
            for t in tags.split(","):
                t_clean = t.strip()
                if t_clean and t_clean != "一般" and t_clean not in item["tags_list"]:
                    item["tags_list"].append(t_clean)

    return list(grouped.values())

def generate_index_html():
    raw_videos = get_all_videos()
    all_merged_videos = merge_videos_by_code(raw_videos)
    # 依目前最新的爬蟲關鍵字與「中文」必要條件刷新顯示清單（不刪除資料庫歷史庫存）
    merged_videos = [item for item in all_merged_videos if item_matches_current_rules(item)]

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
    def video_sort_key(item):
        is_new_flag = 1 if check_is_new(item["created_at"]) else 0
        rel_clean = item["release_date"]
        rel_sort_val = rel_clean if (rel_clean and rel_clean != "未知") else "0000-00-00"
        return (is_new_flag, rel_sort_val, item["created_at"], item["max_id"])

    source_order = ["jable", "missav", "other"]

    for item in sorted(merged_videos, key=video_sort_key, reverse=True):
        title = item["title"]
        cover_img = item["cover_url"] or "https://via.placeholder.com/300x180?text=No+Cover"
        actress_raw = item["actress"]
        actress_display = actress_raw if actress_raw else "未知/多人"
        if actress_raw:
            for act in actress_raw.split(","):
                cleaned_act = act.strip()
                if cleaned_act and cleaned_act != "未知":
                    all_actresses.add(cleaned_act)

        tags_list = item["tags_list"]
        for t in tags_list:
            all_tags_set.add(t)
        tags_str = ", ".join(tags_list) if tags_list else "無標籤"

        crawled_full = item["created_at"]
        release_date_str = item["release_date"] if item["release_date"] else "未知"
        is_recent_new = check_is_new(crawled_full)
        new_badge_html = '<span class="new-badge">🆕 新收錄</span>' if is_recent_new else ""

        ordered_sources = [k for k in source_order if k in item["sources"]]
        source_keys_attr = " ".join(ordered_sources)
        buttons_html = "".join([
            f'<a href="{item["sources"][sk][1]}" target="_blank" class="btn btn-{sk}">前往 {item["sources"][sk][0]}</a>'
            for sk in ordered_sources
        ])

        safe_title_attr = html.escape(title.lower(), quote=True)
        safe_title_text = html.escape(title)
        safe_actress_attr = html.escape(actress_display.lower(), quote=True)
        safe_actress_text = html.escape(actress_display)
        safe_tags_attr = html.escape(tags_str.lower(), quote=True)
        safe_tags_text = html.escape(tags_str)

        cards_html += f"""
        <div class="card{' card-new' if is_recent_new else ''}" data-is-new="{1 if is_recent_new else 0}" data-source="{source_keys_attr}" data-title="{safe_title_attr}" data-actress="{safe_actress_attr}" data-tags="{safe_tags_attr}" data-release="{release_date_str}" data-crawled="{crawled_full}">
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
                    {buttons_html}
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

    html_template = """<!DOCTYPE html>
<html lang="zh-TW">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta http-equiv="Cache-Control" content="no-cache, no-store, must-revalidate">
    <meta http-equiv="Pragma" content="no-cache">
    <meta http-equiv="Expires" content="0">
    <title>Jable & MissAv 影片自動典藏庫 - 台灣時間 (UTC+8)</title>
    <style>
        * { box-sizing: border-box; margin: 0; padding: 0; }
        body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #0b0f19; color: #f8fafc; padding: 24px 16px; }
        .header { text-align: center; margin-bottom: 24px; }
        .header h1 { font-size: 1.8rem; color: #38bdf8; margin-bottom: 6px; }
        .header p { color: #94a3b8; font-size: 0.9rem; }
        .build-time { font-size: 0.85rem; color: #38bdf8; margin-top: 6px; font-weight: 500; }
        .filter-panel { max-width: 1400px; margin: 0 auto 28px; background: #1e293b; padding: 18px; border-radius: 12px; display: flex; flex-direction: column; gap: 14px; }
        .filter-row { display: flex; flex-wrap: wrap; gap: 14px; align-items: center; justify-content: space-between; }
        .filter-item { display: flex; align-items: center; gap: 8px; }
        .filter-item label { font-size: 0.85rem; color: #94a3b8; white-space: nowrap; }
        .filter-item select, .search-box { background: #0f172a; border: 1px solid #334155; color: #f1f5f9; padding: 8px 12px; border-radius: 6px; font-size: 0.85rem; outline: none; }
        .search-box { width: 280px; }
        .checkbox-container { display: flex; flex-wrap: wrap; gap: 10px; background: #0f172a; padding: 10px 14px; border-radius: 6px; border: 1px solid #334155; max-height: 140px; overflow-y: auto; flex: 1; }
        .checkbox-label { font-size: 0.85rem; color: #cbd5e1; display: flex; align-items: center; gap: 4px; cursor: pointer; }
        .reset-btn { background: #475569; color: #fff; border: none; padding: 8px 16px; border-radius: 6px; cursor: pointer; font-size: 0.85rem; }
        .reset-btn:hover { background: #64748b; }
        .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 20px; max-width: 1400px; margin: 0 auto; }
        .card { background: #1e293b; border-radius: 12px; overflow: hidden; display: flex; flex-direction: column; border: 1px solid transparent; transition: transform 0.2s; }
        .card:hover { transform: translateY(-4px); }
        .card-new { border-color: #38bdf8; box-shadow: 0 0 12px rgba(56, 189, 248, 0.25); }
        .img-wrapper { position: relative; width: 100%; height: 180px; background: #334155; }
        .img-wrapper img { width: 100%; height: 100%; object-fit: cover; }
        .new-badge { position: absolute; top: 8px; left: 8px; background: #ef4444; color: #fff; font-size: 0.72rem; font-weight: 700; padding: 3px 8px; border-radius: 4px; z-index: 2; }
        .card-body { padding: 14px; display: flex; flex-direction: column; gap: 8px; flex: 1; }
        .title { font-size: 0.95rem; font-weight: 600; line-height: 1.4; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
        .meta-row { display: flex; justify-content: space-between; align-items: center; font-size: 0.75rem; }
        .actress-badge { background: #0284c7; color: #fff; padding: 2px 8px; border-radius: 4px; max-width: 60%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
        .date { color: #94a3b8; }
        .crawled-time { font-size: 0.72rem; color: #64748b; }
        .tags { font-size: 0.75rem; color: #94a3b8; background: #0f172a; padding: 4px 8px; border-radius: 4px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
        .footer { display: flex; justify-content: flex-end; gap: 8px; flex-wrap: wrap; margin-top: auto; }
        .btn { background: #0284c7; color: #fff; text-decoration: none; padding: 6px 12px; border-radius: 6px; font-size: 0.82rem; font-weight: 500; }
        .btn-jable { background: #d97706; }
        .btn-jable:hover { background: #b45309; }
        .btn-missav { background: #db2777; }
        .btn-missav:hover { background: #be185d; }
        .empty-msg { text-align: center; grid-column: 1 / -1; color: #94a3b8; padding: 40px; display: none; }
    </style>
</head>
<body>
    <div class="header">
        <h1>Jable & MissAv 影片自動典藏庫</h1>
        <p>目前符合規則 <span id="total-count">{total_count}</span> 部不重複影片 | 篩選顯示 <span id="visible-count">{visible_count}</span> 部</p>
        <div class="build-time">🕒 最後更新時間 (台灣時間): {build_time}</div>
    </div>
    <div class="filter-panel">
        <div class="filter-row">
            <div class="filter-item">
                <label for="search-input">🔍 番號/片名搜尋:</label>
                <input type="text" id="search-input" class="search-box" placeholder="輸入番號、片名或女優 (例: MIKR-139)">
            </div>
            <button class="reset-btn" onclick="resetFilters()">重設條件</button>
        </div>
        <div class="filter-row">
            <div class="checkbox-container">{checkboxes_html}</div>
        </div>
        <div class="filter-row">
            <div class="filter-item">
                <label for="source-select">來源篩選:</label>
                <select id="source-select">
                    <option value="">全部來源</option>
                    <option value="jable">Jable</option>
                    <option value="missav">MissAv</option>
                </select>
            </div>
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
        const sourceSelect = document.getElementById('source-select');
        const actressSelect = document.getElementById('actress-select');
        const sortSelect = document.getElementById('sort-select');
        const visibleCountSpan = document.getElementById('visible-count');
        const emptyMsg = document.getElementById('empty-msg');
        const grid = document.getElementById('video-grid');
        const cards = Array.from(document.querySelectorAll('.card'));

        function applyFilter() {
            const query = searchInput.value.trim().toLowerCase();
            const selectedKeywords = Array.from(keywordCheckboxes).filter(cb => cb.checked).map(cb => cb.value.toLowerCase());
            const sourceVal = sourceSelect.value.trim().toLowerCase();
            const actressVal = actressSelect.value.trim().toLowerCase();
            let visible = 0;
            cards.forEach(card => {
                const title = card.dataset.title || '';
                const sources = (card.dataset.source || '').split(' ');
                const actress = card.dataset.actress || '';
                const tags = card.dataset.tags || '';
                const ok = (!query || title.includes(query) || actress.includes(query))
                    && (!sourceVal || sources.includes(sourceVal))
                    && (selectedKeywords.length === 0 || selectedKeywords.some(kw => tags.includes(kw)))
                    && (!actressVal || actress.includes(actressVal));
                card.style.display = ok ? 'flex' : 'none';
                if (ok) visible++;
            });
            visibleCountSpan.textContent = visible;
            emptyMsg.style.display = visible === 0 ? 'block' : 'none';
        }

        function applySort() {
            const mode = sortSelect.value;
            const sorted = cards.slice().sort((a, b) => {
                const isNewA = Number(a.dataset.isNew || 0), isNewB = Number(b.dataset.isNew || 0);
                const cA = a.dataset.crawled || '', cB = b.dataset.crawled || '';
                const rA = a.dataset.release || '', rB = b.dataset.release || '';
                const vDescA = (rA && rA !== '未知') ? rA : '0000-00-00';
                const vDescB = (rB && rB !== '未知') ? rB : '0000-00-00';
                const vAscA = (rA && rA !== '未知') ? rA : '9999-99-99';
                const vAscB = (rB && rB !== '未知') ? rB : '9999-99-99';
                if (mode === 'new-release-desc') return (isNewB - isNewA) || vDescB.localeCompare(vDescA) || cB.localeCompare(cA);
                if (mode === 'crawled-desc') return cB.localeCompare(cA);
                if (mode === 'crawled-asc') return cA.localeCompare(cB);
                if (mode === 'release-desc') return vDescB.localeCompare(vDescA) || cB.localeCompare(cA);
                if (mode === 'release-asc') return vAscA.localeCompare(vAscB) || cA.localeCompare(cB);
                return 0;
            });
            sorted.forEach(card => grid.appendChild(card));
        }

        function resetFilters() {
            searchInput.value = '';
            keywordCheckboxes.forEach(cb => cb.checked = false);
            sourceSelect.value = '';
            actressSelect.value = '';
            sortSelect.value = 'new-release-desc';
            applySort();
            applyFilter();
        }

        searchInput.addEventListener('input', applyFilter);
        keywordCheckboxes.forEach(cb => cb.addEventListener('change', applyFilter));
        sourceSelect.addEventListener('change', applyFilter);
        actressSelect.addEventListener('change', applyFilter);
        sortSelect.addEventListener('change', () => { applySort(); applyFilter(); });
        applySort();
        applyFilter();
    </script>
</body>
</html>
"""

    html_content = (
        html_template
        .replace("{total_count}", str(len(merged_videos)))
        .replace("{visible_count}", str(len(merged_videos)))
        .replace("{build_time}", current_build_time)
        .replace("{checkboxes_html}", checkboxes_html)
        .replace("{actress_options}", actress_options)
        .replace("{cards_html}", cards_html)
    )

    with open("index.html", "w", encoding="utf-8") as f:
        f.write(html_content)
    print(
        f"✅ 已產出 index.html（資料庫原始 {len(raw_videos)} 筆 → 依番號合併 {len(all_merged_videos)} 部 → "
        f"符合最新規則顯示 {len(merged_videos)} 部，台灣時間: {current_build_time}）"
    )

def send_email_report(new_videos):
    if not new_videos or not SENDER_EMAIL or not SENDER_PASSWORD:
        return
    sorted_new = sorted(
        new_videos,
        key=lambda x: x.get("release_date") if (x.get("release_date") and x.get("release_date") != "未知") else "0000-00-00",
        reverse=True
    )
    items_html = "".join([
        f'<div style="border:1px solid #e2e8f0;border-radius:8px;padding:12px;margin-bottom:12px;">'
        f'<img src="{v["cover_url"]}" style="width:160px;height:100px;object-fit:cover;border-radius:4px;" referrerpolicy="no-referrer">'
        f'<h4 style="margin:6px 0;">{html.escape(v["title"])} (女優: {html.escape(v["actress"])})</h4>'
        f'<p style="margin:4px 0;color:#64748b;font-size:12px;">上架日期: {v.get("release_date") or "未知"}</p>'
        f'<a href="{v["video_url"]}" target="_blank">前往觀看</a></div>'
        for v in sorted_new
    ])
    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"【每日影片爬蟲報告】今日新發現 {len(sorted_new)} 部符合條件的影片"
    msg["From"] = SENDER_EMAIL
    msg["To"] = RECIPIENT_EMAIL
    msg.attach(MIMEText(f"<h2>今日更新通知 (台灣時間: {get_taiwan_now_str()})</h2><p>本次新收錄 <strong>{len(sorted_new)}</strong> 部：</p>{items_html}", "html", "utf-8"))
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(SENDER_EMAIL, SENDER_PASSWORD)
            server.sendmail(SENDER_EMAIL, RECIPIENT_EMAIL, msg.as_string())
        print("✅ 郵件寄送成功！")
    except Exception as e:
        print(f"❌ 郵件寄送失敗: {e}")

async def is_cf_challenge(page):
    try:
        title = (await page.title()).lower()
        if any(k in title for k in ["just a moment", "請稍候", "请稍候", "checking your browser", "challenge", "attention required", "verify you are human"]):
            return True
        if await page.locator('#challenge-running, #challenge-form, #cf-turnstile, iframe[src*="challenges.cloudflare.com"], #cf-challenge-running').count() > 0:
            return True
        return False
    except Exception:
        return False

async def wait_until_cf_cleared(page, max_wait_sec=45):
    for _ in range(max_wait_sec):
        if not await is_cf_challenge(page):
            if await page.locator('.video-img-box, a[href*="/videos/"], h1, h4, .video-info').count() > 0:
                return True
            title = await page.title()
            if title.strip() and title.strip().lower() != "jable.tv":
                return True
        try:
            for frame in page.frames:
                if "challenges.cloudflare.com" in frame.url:
                    cb = frame.locator('input[type="checkbox"], .ctp-checkbox-label, #challenge-stage')
                    if await cb.count() > 0:
                        await cb.first.click(timeout=2000)
                        await page.wait_for_timeout(2000)
                        break
        except Exception:
            pass
        await page.wait_for_timeout(1000)
    return not await is_cf_challenge(page)

async def safe_navigate(page, url, is_category=True, max_retries=2):
    for attempt in range(1, max_retries + 1):
        try:
            await page.goto(url, timeout=60000, wait_until="domcontentloaded")
            cleared = await wait_until_cf_cleared(page, max_wait_sec=40)
            if is_category:
                try:
                    await page.wait_for_selector('.video-img-box, a[href*="/videos/"], div.col-6', timeout=15000)
                except Exception:
                    pass
            await page.wait_for_timeout(2000)
            if not cleared:
                title = await page.title()
                print(f"    ⚠️ Cloudflare 驗證超時 ({url})，當前標題: '{title}'")
                if attempt < max_retries:
                    await page.wait_for_timeout(3000)
                    continue
                return False
            return True
        except Exception as e:
            print(f"    ⚠️ 導航失敗 ({url}, 第 {attempt} 次): {e}")
            if attempt < max_retries:
                await page.wait_for_timeout(3000)
                continue
    return False

def extract_field_after_label(soup, labels):
    """依欄位標籤（支援繁／簡體多個候選名稱）擷取對應內容"""
    if isinstance(labels, str):
        labels = [labels]
    for label in labels:
        pattern = re.compile(rf"{label}\s*[:：]")
        for node in soup.find_all(string=pattern):
            container = node.find_parent(["div", "p", "li", "tr", "section"]) or node.parent
            if container and container.name in ["span", "b", "strong", "label", "a"]:
                container = container.parent
            if container:
                links = [
                    a.get_text(strip=True) for a in container.find_all("a")
                    if a.get_text(strip=True) and not re.search(pattern, a.get_text(strip=True))
                ]
                if links:
                    return ", ".join(list(dict.fromkeys(links)))
                m = re.search(rf"{label}\s*[:：]\s*(.+)", container.get_text(" ", strip=True))
                if m:
                    return re.split(r"\s+(?:類型|类型|女優|女优|番號|番号|標籤|标签|發行日期|发行日期|發布日期|发布日期|導演|导演|片商)[:：]", m.group(1).strip())[0].strip()
    return ""

def extract_jable_release_date(detail_soup, card_sub_title=""):
    for container in detail_soup.select(".info-header, .video-info, .header-tags, div.header-left"):
        for s in container.find_all(["span", "p", "div"]):
            text = s.get_text(strip=True)
            m = re.search(r"\b(20\d{2}[-/]\d{2}[-/]\d{2})\b", text)
            if m:
                return m.group(1).replace("/", "-")
            tw_today = get_taiwan_now().date()
            m_days = re.search(r"(\d+)\s*天前", text)
            if m_days:
                return str(tw_today - timedelta(days=int(m_days.group(1))))
            m_months = re.search(r"(\d+)\s*個月前", text)
            if m_months:
                return str(tw_today - timedelta(days=int(m_months.group(1)) * 30))
            m_years = re.search(r"(\d+)\s*年前", text)
            if m_years:
                return str(tw_today - timedelta(days=int(m_years.group(1)) * 365))
    if card_sub_title:
        m = re.search(r"\b(20\d{2}[-/]\d{2}[-/]\d{2})\b", card_sub_title)
        if m:
            return m.group(1).replace("/", "-")
        tw_today = get_taiwan_now().date()
        m_days = re.search(r"(\d+)\s*天前", card_sub_title)
        if m_days:
            return str(tw_today - timedelta(days=int(m_days.group(1))))
    return ""

def extract_missav_release_date(soup):
    val = extract_field_after_label(soup, ["發行日期", "发行日期", "發布日期", "发布日期", "上映日期"])
    if val:
        m = re.search(r"\b(20\d{2}[-/]\d{2}[-/]\d{2})\b", val)
        if m:
            return m.group(1).replace("/", "-")
    for prop in ["og:release_date", "video:release_date"]:
        meta = soup.select_one(f'meta[property="{prop}"], meta[name="{prop}"]')
        if meta and meta.get("content"):
            m = re.search(r"\b(20\d{2}[-/]\d{2}[-/]\d{2})\b", meta["content"])
            if m:
                return m.group(1).replace("/", "-")
    return ""

async def run_scraper():
    init_db()

    missav_sources = [
        ("中文字幕", "https://missav.ws/dm278/chinese-subtitle"),
        ("最新發售", "https://missav.ws/dm635/release"),
    ]
    seen_urls = set()
    newly_added_videos = []
    run_base_time_str = get_taiwan_now_str()

    async with Stealth().use_async(async_playwright()) as p:
        browser = await p.chromium.launch(
            headless=True,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-infobars",
                "--disable-dev-shm-usage",
                "--lang=zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
            ]
        )
        try:
            context = await browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                viewport={"width": 1920, "height": 1080},
                locale="zh-TW",
                timezone_id="Asia/Taipei",
            )
            page = await context.new_page()

            # 0. Jable 首頁預熱
            print(f"🌐 [{get_taiwan_now_str()}] 正在連線 Jable.tv 首頁預熱與建立連線憑證...")
            await safe_navigate(page, "https://jable.tv/", is_category=False, max_retries=2)
            await page.wait_for_timeout(3000)

            # 1. 爬取 Jable.tv (前 2 頁)
            print(f"🌐 [{get_taiwan_now_str()}] 開始掃描 Jable.tv 清單頁...")
            for page_num in range(1, 3):
                target_url = "https://jable.tv/categories/chinese-subtitle/" if page_num == 1 else f"https://jable.tv/categories/chinese-subtitle/{page_num}/"
                print(f"正在掃描 Jable 第 {page_num}/2 頁: {target_url}")
                if not await safe_navigate(page, target_url, is_category=True, max_retries=2):
                    print(f"  ❌ 無法進入 Jable 第 {page_num} 頁，跳過該頁")
                    continue
                for _ in range(4):
                    await page.evaluate("window.scrollTo(0, document.body.scrollHeight);")
                    await page.wait_for_timeout(1000)
                soup = BeautifulSoup(await page.content(), "html.parser")
                boxes = soup.select(".video-img-box") or soup.select('div.col-6.col-sm-4.col-lg-3, div[class*="video-img-box"]')
                print(f"  -> Jable 第 {page_num} 頁抓到 {len(boxes)} 個影片方塊")

                for box in boxes:
                    link_elem = box.find("a", href=True)
                    if not link_elem or "/videos/" not in link_elem["href"]:
                        continue
                    full_url = link_elem["href"] if link_elem["href"].startswith("http") else f"https://jable.tv{link_elem['href']}"
                    if full_url in seen_urls:
                        continue
                    seen_urls.add(full_url)
                    sub = box.select_one(".sub-title, .inactive-color")
                    card_sub = sub.get_text(strip=True) if sub else ""
                    try:
                        await page.wait_for_timeout(random.randint(1200, 2500))
                        if not await safe_navigate(page, full_url, is_category=False, max_retries=2):
                            continue
                        detail = BeautifulSoup(await page.content(), "html.parser")
                        title_elem = detail.select_one("h4") or detail.select_one("h1") or detail.find("title")
                        video_title = title_elem.text.strip().replace(" - Jable.tv", "").strip() if title_elem else "未知標題"
                        img_meta = detail.select_one('meta[property="og:image"]')
                        cover_url = img_meta.get("content") if img_meta else ""
                        actress_name = video_title.split()[-1].strip() if video_title.split() else "未知"
                        release_date = extract_jable_release_date(detail, card_sub)

                        tags_list = []
                        tag_hrefs = []
                        for a_elem in detail.select("h5.tags.h6-md a[href]"):
                            txt = a_elem.text.strip()
                            if txt and "此作品曾在本站上傳" not in txt:
                                tags_list.append(txt)
                            tag_hrefs.append(a_elem.get("href", ""))

                        tags_str = ", ".join(tags_list) if tags_list else "一般"
                        # Jable 嚴格雙條件：必須具備「中文」且命中目標關鍵字
                        matched = matches_all_conditions(tags_str, hrefs=tag_hrefs, target_slugs=JABLE_TARGET_PATHS, title=video_title)

                        if matched:
                            if not any(kw in tags_str for kw in REQUIRED_CHINESE_KEYWORDS):
                                tags_str = f"中文字幕, {tags_str}" if tags_str != "一般" else "中文字幕"
                            if save_video(video_title, cover_url, tags_str, actress_name, full_url, release_date, run_base_time_str):
                                newly_added_videos.append({"title": video_title, "cover_url": cover_url, "tags": tags_str, "actress": actress_name, "video_url": full_url, "release_date": release_date})
                                print(f"  🆕 [Jable 新收錄置頂] {video_title} (上架: {release_date or '未知'}) (標籤: {tags_str})")
                            else:
                                print(f"  📌 [Jable 已存在] {video_title}")
                    except Exception as e:
                        print(f"    ⚠️ 解析 Jable 內頁失敗 ({full_url}): {e}")
                        continue

            # 2. 爬取 MissAv (中文字幕 + 最新發售，各前 2 頁)
            for source_name, base_url in missav_sources:
                print(f"🌐 [{get_taiwan_now_str()}] 開始掃描 MissAv [{source_name}] ({base_url})...")
                for page_num in range(1, 3):
                    missav_url = base_url if page_num == 1 else f"{base_url}?page={page_num}"
                    print(f"正在掃描 MissAv [{source_name}] 第 {page_num}/2 頁: {missav_url}")
                    if not await safe_navigate(page, missav_url, is_category=True, max_retries=2):
                        print(f"  ❌ 無法進入 MissAv [{source_name}] 第 {page_num} 頁，跳過該頁")
                        continue
                    for _ in range(4):
                        await page.evaluate("window.scrollTo(0, document.body.scrollHeight);")
                        await page.wait_for_timeout(1500)
                    soup = BeautifulSoup(await page.content(), "html.parser")
                    urls = []
                    for a in soup.find_all("a", href=True):
                        href = a["href"].strip()
                        if any(p in href for p in ["/genres/", "/tags/", "/actresses/", "/actress/", "/makers/", "/series/", "login", "search", "page="]):
                            continue
                        if re.search(r"[a-zA-Z0-9]+-\d+", href):
                            full_url = (href if href.startswith("http") else f"https://missav.ws/{href.lstrip('/')}").split("?")[0].rstrip("/")
                            if full_url not in seen_urls:
                                seen_urls.add(full_url)
                                urls.append(full_url)
                    print(f"  -> MissAv [{source_name}] 第 {page_num} 頁精準辨識出 {len(urls)} 部待檢查影片")

                    for video_url in urls:
                        try:
                            await page.wait_for_timeout(random.randint(1000, 2000))
                            if not await safe_navigate(page, video_url, is_category=False, max_retries=2):
                                continue
                            detail = BeautifulSoup(await page.content(), "html.parser")
                            for tag in detail.find_all(["header", "footer"]):
                                tag.decompose()
                            title_elem = detail.select_one("h1") or detail.find("title")
                            video_title = title_elem.text.strip().replace(" - MissAV", "").replace(" - MissAV.com", "").strip() if title_elem else "未知標題"
                            img_meta = detail.select_one('meta[property="og:image"]') or detail.select_one('meta[name="twitter:image"]')
                            cover_url = img_meta.get("content") if img_meta else ""
                            if not cover_url:
                                v_tag = detail.find("video")
                                if v_tag and v_tag.get("poster"):
                                    cover_url = v_tag["poster"]

                            # 女優解析（含繁簡標籤與連結 fallback）
                            actress_name = extract_field_after_label(detail, ["女優", "女优"])
                            if not actress_name:
                                actress_elems = detail.select('a[href*="/actresses/"], a[href*="/actress/"]')
                                actresses = [a.get_text(strip=True) for a in actress_elems if a.get_text(strip=True)]
                                actress_name = ", ".join(list(dict.fromkeys(actresses))) if actresses else "未知"

                            release_date = extract_missav_release_date(detail)

                            # 類型標籤解析（含繁簡標籤與連結 fallback）
                            tags_str = extract_field_after_label(detail, ["類型", "类型"])
                            if not tags_str:
                                genre_elems = detail.select('a[href*="/genres/"]')
                                genres_list = [g.get_text(strip=True) for g in genre_elems if g.get_text(strip=True)]
                                tags_str = ", ".join(list(dict.fromkeys(genres_list))) if genres_list else "一般"

                            genre_hrefs = [g.get("href", "").lower() for g in detail.select('a[href*="/genres/"]')]

                            # MissAv 嚴格雙條件：必須同時具備「中文」且命中目標關鍵字
                            matched = matches_all_conditions(tags_str, hrefs=genre_hrefs, target_slugs=MISSAV_TARGET_SLUGS, title=video_title)

                            if matched:
                                if not any(kw in tags_str for kw in REQUIRED_CHINESE_KEYWORDS):
                                    tags_str = f"中文字幕, {tags_str}" if tags_str != "一般" else "中文字幕"
                                if save_video(video_title, cover_url, tags_str, actress_name, video_url, release_date, run_base_time_str):
                                    newly_added_videos.append({"title": video_title, "cover_url": cover_url, "tags": tags_str, "actress": actress_name, "video_url": video_url, "release_date": release_date})
                                    print(f"  🆕 [MissAv-{source_name} 新收錄置頂] {video_title} (女優: {actress_name}) (發布: {release_date or '未知'}) (類型: {tags_str})")
                                else:
                                    print(f"  📌 [MissAv-{source_name} 已存在] {video_title}")
                            else:
                                print(f"  ⚪ [MissAv-{source_name} 未符合] {video_title} (類型: {tags_str})")
                        except Exception as e:
                            print(f"    ⚠️ 解析 MissAv 內頁失敗 ({video_url}): {e}")
                            continue

            print(f"✅ 雙平台爬取結束！本次新收錄並置頂 {len(newly_added_videos)} 部影片")
            sync_to_google_sheet(newly_added_videos)
            generate_index_html()
            send_email_report(newly_added_videos)
        finally:
            await browser.close()

if __name__ == "__main__":
    if "--refresh-index" in sys.argv:
        init_db()
        generate_index_html()
    else:
        asyncio.run(run_scraper())
