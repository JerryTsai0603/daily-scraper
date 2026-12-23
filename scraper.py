import os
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

print = functools.partial(print, flush=True)

TAIWAN_TZ = timezone(timedelta(hours=8))
DB_FILE = "videos.db"
RECIPIENT_EMAIL = os.getenv("RECIPIENT_EMAIL", "edgedge0603@gmail.com")
SENDER_EMAIL = os.getenv("SENDER_EMAIL")
SENDER_PASSWORD = os.getenv("SENDER_PASSWORD")


def get_taiwan_now():
    return datetime.now(TAIWAN_TZ)


def get_taiwan_now_str(fmt="%Y-%m-%d %H:%M:%S"):
    return get_taiwan_now().strftime(fmt)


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

        cards_html += f"""
        <div class="card{' card-new' if is_recent_new else ''}" data-is-new="{1 if is_recent_new else 0}" data-title="{html.escape(title.lower(), quote=True)}" data-actress="{html.escape(actress_display.lower(), quote=True)}" data-tags="{html.escape((tags or '').lower(), quote=True)}" data-release="{release_date_str}" data-crawled="{crawled_full}">
            <div class="img-wrapper">
                {new_badge_html}
                <img src="{cover_img}" alt="封面" loading="lazy" referrerpolicy="no-referrer">
            </div>
            <div class="card-body">
                <div class="title" title="{html.escape(title, quote=True)}">{html.escape(title)}</div>
                <div class="meta-row">
                    <span class="badge actress-badge">👩 {html.escape(actress_display)}</span>
                    <span class="date">📅 {release_date_str}</span>
                </div>
                <div class="crawled-time">🕒 收錄時間 (台灣): {crawled_full}</div>
                <div class="tags">🏷️ {html.escape(tags or '無標籤')}</div>
                <div class="footer"><a href="{video_url}" target="_blank" class="btn">前往觀看</a></div>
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
    <title>Jable & MissAv 影片自動典藏庫</title>
    <style>
        * {{ box-sizing: border-box; margin: 0; padding: 0; }}
        body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #0b0f19; color: #f8fafc; padding: 24px 16px; }}
        .header {{ text-align: center; margin-bottom: 24px; }}
        .header h1 {{ font-size: 1.8rem; color: #38bdf8; margin-bottom: 6px; }}
        .build-time {{ font-size: 0.85rem; color: #38bdf8; margin-top: 6px; }}
        .filter-panel {{ max-width: 1400px; margin: 0 auto 28px; background: #1e293b; padding: 18px; border-radius: 12px; display: flex; flex-direction: column; gap: 14px; }}
        .filter-row {{ display: flex; flex-wrap: wrap; gap: 14px; align-items: center; justify-content: space-between; }}
        .filter-item {{ display: flex; align-items: center; gap: 8px; }}
        .filter-item select, .search-box {{ background: #0f172a; border: 1px solid #334155; color: #f1f5f9; padding: 8px 12px; border-radius: 6px; }}
        .checkbox-container {{ display: flex; flex-wrap: wrap; gap: 10px; background: #0f172a; padding: 10px 14px; border-radius: 6px; max-height: 140px; overflow-y: auto; flex: 1; }}
        .checkbox-label {{ font-size: 0.85rem; color: #cbd5e1; display: flex; align-items: center; gap: 4px; }}
        .reset-btn {{ background: #475569; color: #fff; border: none; padding: 8px 16px; border-radius: 6px; cursor: pointer; }}
        .grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 20px; max-width: 1400px; margin: 0 auto; }}
        .card {{ background: #1e293b; border-radius: 12px; overflow: hidden; display: flex; flex-direction: column; border: 1px solid transparent; }}
        .card-new {{ border-color: #38bdf8; }}
        .img-wrapper {{ position: relative; height: 180px; background: #334155; }}
        .img-wrapper img {{ width: 100%; height: 100%; object-fit: cover; }}
        .new-badge {{ position: absolute; top: 8px; left: 8px; background: #ef4444; color: #fff; font-size: 0.72rem; font-weight: 700; padding: 3px 8px; border-radius: 4px; }}
        .card-body {{ padding: 14px; display: flex; flex-direction: column; gap: 8px; flex: 1; }}
        .title {{ font-size: 0.95rem; font-weight: 600; }}
        .meta-row {{ display: flex; justify-content: space-between; font-size: 0.75rem; }}
        .actress-badge {{ background: #0284c7; color: #fff; padding: 2px 8px; border-radius: 4px; }}
        .crawled-time, .tags {{ font-size: 0.75rem; color: #94a3b8; }}
        .footer {{ display: flex; justify-content: flex-end; margin-top: auto; }}
        .btn {{ background: #0284c7; color: #fff; text-decoration: none; padding: 6px 14px; border-radius: 6px; font-size: 0.85rem; }}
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
                <label for="search-input">🔍 搜尋:</label>
                <input type="text" id="search-input" class="search-box" placeholder="番號、片名或女優">
            </div>
            <button class="reset-btn" onclick="resetFilters()">重設條件</button>
        </div>
        <div class="filter-row">
            <div class="checkbox-container">{checkboxes_html}</div>
        </div>
        <div class="filter-row">
            <div class="filter-item">
                <label for="actress-select">女優:</label>
                <select id="actress-select"><option value="">全部女優</option>{actress_options}</select>
            </div>
            <div class="filter-item">
                <label for="sort-select">排序:</label>
                <select id="sort-select">
                    <option value="new-release-desc" selected>新收錄優先 → 上架時間由新到舊</option>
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
                if (mode === 'new-release-desc') return (isNewB - isNewA) || vB.localeCompare(vA) || cB.localeCompare(cA);
                if (mode === 'crawled-desc') return cB.localeCompare(cA);
                if (mode === 'crawled-asc') return cA.localeCompare(cB);
                if (mode === 'release-desc') return vB.localeCompare(vA) || cB.localeCompare(cA);
                if (mode === 'release-asc') return vA.localeCompare(vB) || cA.localeCompare(cB);
                return 0;
            }});
            sorted.forEach(card => grid.appendChild(card));
        }}

        function resetFilters() {{
            searchInput.value = '';
            keywordCheckboxes.forEach(cb => cb.checked = false);
            actressSelect.value = '';
            sortSelect.value = 'new-release-desc';
            applySort();
            applyFilter();
        }}

        searchInput.addEventListener('input', applyFilter);
        keywordCheckboxes.forEach(cb => cb.addEventListener('change', applyFilter));
        actressSelect.addEventListener('change', applyFilter);
        sortSelect.addEventListener('change', () => {{ applySort(); applyFilter(); }});
        applySort();
        applyFilter();
    </script>
</body>
</html>"""
    with open("index.html", "w", encoding="utf-8") as f:
        f.write(html_content)
    print(f"✅ 已產出 index.html（共 {len(videos)} 部，台灣時間: {current_build_time}）")


def send_email_report(new_videos):
    if not new_videos or not SENDER_EMAIL or not SENDER_PASSWORD:
        return
    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"【每日影片爬蟲報告】今日新發現 {len(new_videos)} 部符合條件的影片"
    msg["From"] = SENDER_EMAIL
    msg["To"] = RECIPIENT_EMAIL
    items_html = "".join([
        f'<div style="border:1px solid #e2e8f0;border-radius:8px;padding:12px;margin-bottom:12px;">'
        f'<img src="{v["cover_url"]}" style="width:160px;height:100px;object-fit:cover;" referrerpolicy="no-referrer">'
        f'<h4>{html.escape(v["title"])} ({html.escape(v["actress"])})</h4>'
        f'<a href="{v["video_url"]}" target="_blank">前往觀看</a></div>'
        for v in new_videos
    ])
    msg.attach(MIMEText(f"<h2>更新通知 ({get_taiwan_now_str()})</h2>{items_html}", "html", "utf-8"))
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
        if any(k in title for k in ["just a moment", "請稍候", "请稍候", "checking your browser", "challenge"]):
            return True
        if await page.locator('#challenge-running, #challenge-form, #cf-turnstile, iframe[src*="challenges.cloudflare.com"]').count() > 0:
            return True
        return False
    except Exception:
        return False


async def wait_until_cf_cleared(page, max_wait_sec=45):
    for _ in range(max_wait_sec):
        if not await is_cf_challenge(page):
            if await page.locator('.video-img-box, a[href*="/videos/"], h1, h4').count() > 0:
                return True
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
            if cleared:
                return True
        except Exception as e:
            print(f"    ⚠️ 導航失敗 ({url}, 第 {attempt} 次): {e}")
        await page.wait_for_timeout(3000)
    return False


def extract_field_after_label(soup, label):
    pattern = re.compile(rf"{label}\s*[:：]")
    for node in soup.find_all(string=pattern):
        container = node.find_parent(["div", "p", "li", "tr", "section"]) or node.parent
        if container:
            links = [a.get_text(strip=True) for a in container.find_all("a") if a.get_text(strip=True)]
            if links:
                return ", ".join(list(dict.fromkeys(links)))
            m = re.search(rf"{label}\s*[:：]\s*(.+)", container.get_text(" ", strip=True))
            if m:
                return re.split(r"\s+(?:類型|女優|番號|標籤|發行日期|發布日期)[:：]", m.group(1).strip())[0].strip()
    return ""


def extract_release_date(soup, card_sub_title=""):
    for label in ["發行日期", "發布日期", "上映日期"]:
        val = extract_field_after_label(soup, label)
        m = re.search(r"\b(20\d{2}[-/]\d{2}[-/]\d{2})\b", val)
        if m:
            return m.group(1).replace("/", "-")
    for container in soup.select(".info-header, .video-info, .header-tags"):
        m = re.search(r"\b(20\d{2}[-/]\d{2}[-/]\d{2})\b", container.get_text(" ", strip=True))
        if m:
            return m.group(1).replace("/", "-")
    m = re.search(r"\b(20\d{2}[-/]\d{2}[-/]\d{2})\b", card_sub_title)
    return m.group(1).replace("/", "-") if m else ""


async def run_scraper():
    init_db()
    jable_target_paths = ["/tags/pantyhose/", "/tags/black-pantyhose/", "/tags/footjob/"]
    target_genre_keywords = ["ol", "絲襪", "丝袜", "腳交", "脚交", "足交", "戀足", "恋足", "pantyhose", "footjob"]
    seen_urls = set()
    newly_added_videos = []
    run_base_time_str = get_taiwan_now_str()

    async with Stealth().use_async(async_playwright()) as p:
        browser = await p.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled", "--no-sandbox"])
        try:
            context = await browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                viewport={"width": 1920, "height": 1080},
                locale="zh-TW",
                timezone_id="Asia/Taipei",
            )
            page = await context.new_page()
            await safe_navigate(page, "https://jable.tv/", is_category=False)

            for page_num in range(1, 3):
                target_url = "https://jable.tv/categories/chinese-subtitle/" if page_num == 1 else f"https://jable.tv/categories/chinese-subtitle/{page_num}/"
                if not await safe_navigate(page, target_url, is_category=True):
                    continue
                soup = BeautifulSoup(await page.content(), "html.parser")
                for box in soup.select(".video-img-box"):
                    link_elem = box.find("a", href=True)
                    if not link_elem or "/videos/" not in link_elem["href"]:
                        continue
                    full_url = link_elem["href"] if link_elem["href"].startswith("http") else f"https://jable.tv{link_elem['href']}"
                    if full_url in seen_urls:
                        continue
                    seen_urls.add(full_url)
                    sub = box.select_one(".sub-title, .inactive-color")
                    card_sub = sub.get_text(strip=True) if sub else ""
                    await page.wait_for_timeout(random.randint(1200, 2500))
                    await safe_navigate(page, full_url, is_category=False)
                    detail = BeautifulSoup(await page.content(), "html.parser")
                    title_elem = detail.select_one("h4") or detail.select_one("h1") or detail.find("title")
                    video_title = title_elem.text.strip().replace(" - Jable.tv", "").strip() if title_elem else "未知標題"
                    img_meta = detail.select_one('meta[property="og:image"]')
                    cover_url = img_meta.get("content") if img_meta else ""
                    actress_name = video_title.split()[-1].strip() if video_title.split() else "未知"
                    release_date = extract_release_date(detail, card_sub)
                    tags_list, has_target = [], False
                    for a_elem in detail.select("h5.tags.h6-md a[href]"):
                        txt = a_elem.text.strip()
                        if txt and "此作品曾在本站上傳" not in txt:
                            tags_list.append(txt)
                        if any(path in a_elem.get("href", "") for path in jable_target_paths):
                            has_target = True
                    if has_target:
                        tags_str = ", ".join(tags_list) if tags_list else "一般"
                        if save_video(video_title, cover_url, tags_str, actress_name, full_url, release_date, run_base_time_str):
                            newly_added_videos.append({"title": video_title, "cover_url": cover_url, "tags": tags_str, "actress": actress_name, "video_url": full_url})

            for page_num in range(1, 3):
                missav_url = "https://missav.ws/dm278/chinese-subtitle" if page_num == 1 else f"https://missav.ws/dm278/chinese-subtitle?page={page_num}"
                if not await safe_navigate(page, missav_url, is_category=True):
                    continue
                soup = BeautifulSoup(await page.content(), "html.parser")
                urls = []
                for a in soup.find_all("a", href=True):
                    href = a["href"].strip()
                    if any(p in href for p in ["/genres/", "/tags/", "/actresses/", "/actress/", "login", "search", "page="]):
                        continue
                    if re.search(r"[a-zA-Z0-9]+-\d+", href):
                        full_url = (href if href.startswith("http") else f"https://missav.ws/{href.lstrip('/')}").split("?")[0].rstrip("/")
                        if full_url not in seen_urls:
                            seen_urls.add(full_url)
                            urls.append(full_url)
                for video_url in urls:
                    try:
                        await page.wait_for_timeout(random.randint(1000, 2000))
                        await safe_navigate(page, video_url, is_category=False)
                        detail = BeautifulSoup(await page.content(), "html.parser")
                        for tag in detail.find_all(["header", "footer"]):
                            tag.decompose()
                        title_elem = detail.select_one("h1") or detail.find("title")
                        video_title = title_elem.text.strip().replace(" - MissAV", "").strip() if title_elem else "未知標題"
                        img_meta = detail.select_one('meta[property="og:image"]')
                        cover_url = img_meta.get("content") if img_meta else ""
                        actress_name = extract_field_after_label(detail, "女優") or "未知"
                        release_date = extract_release_date(detail)
                        tags_str = extract_field_after_label(detail, "類型") or "一般"
                        matched = any(kw in tags_str.lower() for kw in target_genre_keywords) or any(
                            slug in g.get("href", "").lower()
                            for g in detail.select('a[href*="/genres/"]')
                            for slug in ["/ol", "/pantyhose", "/black-pantyhose", "/footjob", "/feet"]
                        )
                        if matched and save_video(video_title, cover_url, tags_str, actress_name, video_url, release_date, run_base_time_str):
                            newly_added_videos.append({"title": video_title, "cover_url": cover_url, "tags": tags_str, "actress": actress_name, "video_url": video_url})
                    except Exception:
                        continue

            generate_index_html()
            send_email_report(newly_added_videos)
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(run_scraper())
