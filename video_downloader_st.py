"""
Video Downloader — Streamlit Edition
Pobieraj filmy z YouTube, Instagram, Facebook, TikTok, Vimeo i innych.
"""

import streamlit as st
import os
import sys
import shutil
import tempfile
import re
import json
import requests
import traceback
from pathlib import Path
from urllib.parse import urljoin, urlparse, parse_qs, urlencode, urlunparse

try:
    import yt_dlp
    YTDLP_VER = getattr(getattr(yt_dlp, 'version', None), '__version__', '?')
except ImportError:
    st.error("yt-dlp nie jest zainstalowane: `pip install yt-dlp`")
    st.stop()


# ─── Utility functions ───────────────────────────────────────────────

def check_ffmpeg():
    if shutil.which('ffmpeg'):
        return True
    if sys.platform == 'darwin':
        for p in ['/opt/homebrew/bin', '/usr/local/bin', '/opt/local/bin']:
            if os.path.exists(os.path.join(p, 'ffmpeg')):
                os.environ['PATH'] = p + ':' + os.environ.get('PATH', '')
                return True
    return False


def format_size(b):
    if not b:
        return "?"
    for u in ['B', 'KB', 'MB', 'GB']:
        if b < 1024:
            return f"{b:.1f}{u}"
        b /= 1024
    return f"{b:.1f}TB"


def format_time(s):
    if not s:
        return "--:--"
    s = int(s)
    h, m, sec = s // 3600, (s % 3600) // 60, s % 60
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def is_instagram_url(url):
    u = url.lower()
    return 'instagram.com' in u or 'instagr.am' in u


def is_facebook_url(url):
    u = url.lower()
    return any(d in u for d in [
        'facebook.com', 'fb.watch', 'fb.com',
        'fbcdn.net', 'web.facebook.com', 'm.facebook.com',
    ])


def clean_url(url):
    try:
        parsed = urlparse(url)
        params = parse_qs(parsed.query)
        drop = {'utm_source', 'utm_medium', 'utm_campaign', 'igsh', 'igshid',
                'fbclid', 'mibextid', 'ref', 'locale', '__tn__', '__cft__',
                'sfnsn', 'extid', 'id_tracking'}
        cleaned = {k: v[0] for k, v in params.items() if k.lower() not in drop}
        new_query = urlencode(cleaned) if cleaned else ''
        return urlunparse(parsed._replace(query=new_query))
    except Exception:
        return url


# ─── HTML Scraper ────────────────────────────────────────────────────

def scrape_video_urls(page_url, cookies_path=None):
    """Scrape a webpage for direct video file URLs."""
    headers = {
        'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
                      'AppleWebKit/537.36 (KHTML, like Gecko) '
                      'Chrome/131.0.0.0 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,*/*',
    }

    cookie_jar = None
    if cookies_path:
        try:
            from http.cookiejar import MozillaCookieJar
            cj = MozillaCookieJar(cookies_path)
            cj.load(ignore_discard=True, ignore_expires=True)
            cookie_jar = cj
        except Exception:
            pass

    try:
        resp = requests.get(page_url, headers=headers, cookies=cookie_jar, timeout=15)
        resp.raise_for_status()
        html = resp.text
    except Exception:
        return []

    found = []
    seen_urls = set()

    # Pattern 1: <video> and <source> tags
    for pattern in [
        r'<source[^>]+src=["\']([^"\']+\.(?:mp4|webm|m3u8)[^"\']*)["\']',
        r'<video[^>]+src=["\']([^"\']+\.(?:mp4|webm|m3u8)[^"\']*)["\']',
    ]:
        for m in re.finditer(pattern, html, re.IGNORECASE):
            url = urljoin(page_url, m.group(1))
            if url not in seen_urls:
                seen_urls.add(url)
                found.append(url)

    # Pattern 2: direct .mp4/.webm URLs
    for m in re.finditer(
        r'["\']((https?://[^"\']+\.(?:mp4|webm))(?:\?[^"\']*)?)["\']',
        html, re.IGNORECASE
    ):
        url = m.group(1)
        if url not in seen_urls and 'pixel' not in url.lower() and 'tracker' not in url.lower():
            seen_urls.add(url)
            found.append(url)

    # Pattern 3-4: og:video meta tags
    for pat in [
        r'<meta[^>]+(?:property|name)=["\']og:video(?::url)?["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']og:video(?::url)?["\']',
    ]:
        for m in re.finditer(pat, html, re.IGNORECASE):
            url = urljoin(page_url, m.group(1))
            if url not in seen_urls:
                seen_urls.add(url)
                found.insert(0, url)

    # Pattern 5: JS insertVideo() calls (sadol.pl style)
    video_host = None
    host_match = re.search(r"videoHost\s*=\s*['\"]([^'\"]+)['\"]", html)
    if host_match:
        video_host = host_match.group(1).rstrip('/')

    media_token = ''
    token_match = re.search(r"mediaSecureToken\s*=\s*['\"]([^'\"]*)['\"]", html)
    if token_match and token_match.group(1):
        media_token = token_match.group(1)

    # Try fetching token from endpoint
    token_url_match = re.search(r"mediaSecureTokenUrl\s*=\s*['\"]([^'\"]+)['\"]", html)
    if not media_token and token_url_match:
        token_path = token_url_match.group(1)
        parsed = urlparse(page_url)
        token_full_url = f"{parsed.scheme}://{parsed.netloc}{token_path}"
        try:
            token_resp = requests.get(token_full_url, headers={
                'User-Agent': headers['User-Agent'],
                'Referer': page_url,
                'X-Requested-With': 'XMLHttpRequest',
            }, cookies=cookie_jar, timeout=10)
            if token_resp.ok:
                tt = token_resp.text.strip()
                if tt:
                    if tt.startswith('?') or tt.startswith('&'):
                        media_token = tt
                    else:
                        try:
                            td = json.loads(tt)
                            media_token = td.get('token', td.get('t', ''))
                            if media_token and not media_token.startswith('?'):
                                media_token = f'?{media_token}'
                        except (json.JSONDecodeError, AttributeError):
                            media_token = f'?t={tt}'
        except Exception:
            pass

    for m in re.finditer(
        r"insertVideo\s*\(\s*['\"][^'\"]*['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*,\s*(\d+)", html
    ):
        source_path = m.group(1)
        if video_host:
            url = f"{video_host}/{source_path}.mp4{media_token}"
        else:
            url = urljoin(page_url, f"{source_path}.mp4{media_token}")
        if url not in seen_urls:
            seen_urls.add(url)
            found.insert(0, url)

    # Pattern 6: generic JS video source patterns
    for m in re.finditer(
        r'(?:source|file|src|video_url|videoUrl|mp4|video_src)\s*[:=]\s*["\']'
        r'(https?://[^"\']+\.(?:mp4|webm|m3u8)[^"\']*)["\']',
        html, re.IGNORECASE
    ):
        url = m.group(1)
        if url not in seen_urls and 'pixel' not in url.lower():
            seen_urls.add(url)
            found.append(url)

    results = []
    for i, url in enumerate(found):
        ext = 'mp4'
        if '.webm' in url.lower():
            ext = 'webm'
        elif '.m3u8' in url.lower():
            ext = 'm3u8'
        results.append({
            'format_id': f'scraped_{i}',
            'url': url,
            'ext': ext,
            'vcodec': 'h264',
            'acodec': 'aac',
            'quality': -i,
            'format_note': 'scraped from page',
        })
    return results


# ─── Analysis ────────────────────────────────────────────────────────

def analyze_url(url, cookies_path=None, status_callback=None):
    """Analyze URL and return video info dict or raise Exception."""
    url = clean_url(url)

    def emit(msg):
        if status_callback:
            status_callback(msg)

    opts = {
        'quiet': True,
        'no_warnings': True,
        'socket_timeout': 15,
    }
    if cookies_path:
        opts['cookiefile'] = cookies_path

    # Try yt-dlp
    emit("Analizuję...")
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if info:
                info = enrich_with_scraper(info, url, cookies_path, emit)
                return info
    except Exception as e:
        first_error = e

        # Retry without cookies on geo errors
        if cookies_path and is_geo_or_cookie_error(e):
            emit("Ponawiam bez cookies...")
            opts_clean = {
                'quiet': True, 'no_warnings': True, 'socket_timeout': 15,
            }
            try:
                with yt_dlp.YoutubeDL(opts_clean) as ydl:
                    info = ydl.extract_info(url, download=False)
                    if info:
                        info['_no_cookies'] = True
                        info = enrich_with_scraper(info, url, cookies_path, emit)
                        return info
            except Exception:
                pass

        # Fallback: pure HTML scrape
        emit("Szukam wideo na stronie...")
        scraped = scrape_video_urls(url, cookies_path)
        if scraped:
            return {
                'title': url.split('/')[-1].split('.')[0].split('?')[0][:80] or 'Video',
                'formats': scraped,
                'extractor': 'scraper',
                '_source': 'scraper',
                'webpage_url': url,
            }

        raise first_error


def enrich_with_scraper(info, url, cookies_path, emit):
    formats = info.get('formats', [])
    has_video = any(
        f.get('vcodec', 'none') != 'none' and f.get('height')
        for f in formats
    )
    if not has_video:
        emit("Szukam dodatkowych formatów...")
        scraped = scrape_video_urls(url, cookies_path)
        if scraped:
            info.setdefault('formats', []).extend(scraped)
            info['_has_scraped'] = True
    return info


def is_geo_or_cookie_error(e):
    err = str(e).lower()
    return any(kw in err for kw in [
        'geo', 'country', 'not available', 'region', 'blocked',
        'unavailable', 'sign in', 'confirm your age',
    ])


# ─── Download ────────────────────────────────────────────────────────

def download_video(url, fmt, tmp_dir, cookies_path=None, video_info=None,
                   ffmpeg_ok=False, merge=False, progress_callback=None):
    """Download video, return filepath or raise Exception."""
    url = clean_url(url)

    def emit_progress(pct, msg):
        if progress_callback:
            progress_callback(pct, msg)

    source = (video_info or {}).get('_source', '')
    is_scraped_fmt = fmt and fmt.startswith('scraped_')
    use_direct = (source == 'scraper') or is_scraped_fmt

    if source == 'instaloader':
        return _download_instagram(video_info, tmp_dir, emit_progress)

    if use_direct:
        return _download_direct(url, fmt, tmp_dir, cookies_path, video_info, emit_progress)

    return _download_ytdlp(url, fmt, tmp_dir, cookies_path, video_info,
                           ffmpeg_ok, merge, emit_progress)


def _download_instagram(video_info, tmp_dir, emit):
    vid_url = video_info.get('url')
    if not vid_url:
        raise Exception("Instagram: brak URL")

    title = video_info.get('title', 'instagram')
    title = "".join(c for c in title if c.isalnum() or c in ' -_')[:60].strip() or 'instagram'
    ext = 'mp4' if video_info.get('is_video') else 'jpg'
    filepath = os.path.join(tmp_dir, f"{title}.{ext}")

    emit(0, "📥 Instagram: pobieranie...")
    headers = {
        'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
                      'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
    }
    resp = requests.get(vid_url, headers=headers, stream=True, timeout=30)
    resp.raise_for_status()

    total = int(resp.headers.get('content-length', 0))
    downloaded = 0
    with open(filepath, 'wb') as f:
        for chunk in resp.iter_content(chunk_size=65536):
            if chunk:
                f.write(chunk)
                downloaded += len(chunk)
                if total:
                    emit(int(100 * downloaded / total), f"📥 {int(100*downloaded/total)}%")

    return filepath


def _download_direct(url, fmt, tmp_dir, cookies_path, video_info, emit):
    video_url = None
    title = (video_info or {}).get('title', 'video')

    if fmt and fmt.startswith('scraped_'):
        for f in (video_info or {}).get('formats', []):
            if f.get('format_id') == fmt:
                video_url = f['url']
                break

    if not video_url:
        for f in (video_info or {}).get('formats', []):
            if f.get('url'):
                video_url = f['url']
                break

    if not video_url:
        raise Exception("Brak URL do pobrania")

    title = "".join(c for c in title if c.isalnum() or c in ' -_.')[:80].strip() or 'video'
    ext = 'webm' if '.webm' in video_url.lower() else 'mp4'
    filepath = os.path.join(tmp_dir, f"{title}.{ext}")

    page_url = (video_info or {}).get('webpage_url', url)
    parsed = urlparse(page_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"

    # Try yt-dlp download (handles cookies best)
    emit(0, "📥 Pobieranie...")
    try:
        ydl_opts = {
            'outtmpl': os.path.join(tmp_dir, f'{title}.%(ext)s'),
            'quiet': True, 'no_warnings': True, 'noprogress': True,
            'http_headers': {'Referer': page_url, 'Origin': origin},
        }
        if cookies_path:
            ydl_opts['cookiefile'] = cookies_path

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([video_url])

        for ext_try in ['mp4', 'webm', 'mkv']:
            fpath = os.path.join(tmp_dir, f'{title}.{ext_try}')
            if os.path.exists(fpath) and os.path.getsize(fpath) > 0:
                return fpath

        if os.path.exists(filepath) and os.path.getsize(filepath) > 0:
            return filepath
    except Exception:
        pass

    # Fallback: requests
    emit(0, "📥 Pobieranie bezpośrednie...")
    headers = {
        'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
                      'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
        'Referer': page_url, 'Origin': origin, 'Accept': '*/*',
    }
    resp = requests.get(video_url, headers=headers, stream=True, timeout=30)
    if resp.status_code in (200, 206):
        total = int(resp.headers.get('content-length', 0))
        downloaded = 0
        with open(filepath, 'wb') as f:
            for chunk in resp.iter_content(chunk_size=65536):
                if chunk:
                    f.write(chunk)
                    downloaded += len(chunk)
                    if total:
                        emit(int(100 * downloaded / total), f"📥 {int(100*downloaded/total)}%")
        if os.path.exists(filepath) and os.path.getsize(filepath) > 0:
            return filepath

    raise Exception(f"Serwer blokuje pobieranie (HTTP {resp.status_code})")


def _download_ytdlp(url, fmt, tmp_dir, cookies_path, video_info,
                    ffmpeg_ok, merge, emit):
    def hook(d):
        if d.get('status') == 'downloading':
            total = d.get('total_bytes') or d.get('total_bytes_estimate', 0)
            downloaded = d.get('downloaded_bytes', 0)
            pct = int(100 * downloaded / total) if total else 0
            speed = d.get('_speed_str', '').strip()

            info_d = d.get('info_dict', {})
            vc = info_d.get('vcodec', 'none')
            ac = info_d.get('acodec', 'none')
            if vc not in ('none', None) and ac in ('none', None):
                label = "📹 Wideo"
            elif ac not in ('none', None) and vc in ('none', None):
                label = "🔊 Audio"
            else:
                label = "📥 Pobieranie"

            msg = f"{label}: {pct}%"
            if speed:
                msg += f" ({speed})"
            emit(pct, msg)
        elif d.get('status') == 'postprocessing':
            emit(99, "⚙️ Scalanie video + audio...")

    opts = {
        'format': fmt,
        'outtmpl': os.path.join(tmp_dir, '%(title).80s.%(ext)s'),
        'quiet': True, 'progress_hooks': [hook],
    }
    if cookies_path and not (video_info or {}).get('_no_cookies'):
        opts['cookiefile'] = cookies_path
    if merge and ffmpeg_ok:
        opts['merge_output_format'] = 'mp4'
        opts['postprocessor_hooks'] = [hook]

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            fn = ydl.prepare_filename(info)
            if merge and ffmpeg_ok:
                mp4 = Path(fn).with_suffix('.mp4')
                if mp4.exists():
                    fn = str(mp4)
            return fn
    except Exception as e:
        # Retry without cookies on geo errors
        if cookies_path and is_geo_or_cookie_error(e):
            emit(0, "Ponawiam bez cookies...")
            opts.pop('cookiefile', None)
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                    fn = ydl.prepare_filename(info)
                    if merge and ffmpeg_ok:
                        mp4 = Path(fn).with_suffix('.mp4')
                        if mp4.exists():
                            fn = str(mp4)
                    return fn
            except Exception:
                pass

        # Try scraping as last resort
        scraped = scrape_video_urls(url, cookies_path)
        if scraped:
            vi = {'formats': scraped, 'title': 'video', 'webpage_url': url}
            return _download_direct(url, scraped[0]['format_id'],
                                    tmp_dir, cookies_path, vi, emit)

        raise


# ─── Parse formats for display ───────────────────────────────────────

def parse_formats(info, ffmpeg_ok):
    """Return list of (format_id, display_label, category) tuples."""
    va, vo, ao, other = [], [], [], []

    for f in info.get('formats', []):
        fid = f.get('format_id', '')
        ext = f.get('ext', '')
        if not ext or ext == 'mhtml':
            continue
        if 'storyboard' in fid.lower():
            continue

        vc = f.get('vcodec') or 'none'
        ac = f.get('acodec') or 'none'
        has_v = vc != 'none'
        has_a = ac != 'none'
        h = f.get('height')
        sz = format_size(f.get('filesize') or f.get('filesize_approx'))
        tbr = f.get('tbr') or 0

        if has_v and has_a and h:
            va.append((fid, f"{h}p ({ext}) — {sz}", h))
        elif has_v and h:
            vo.append((fid, f"{h}p video — {sz}", h))
        elif has_a and not has_v and ext in ['m4a', 'mp3', 'opus', 'webm', 'ogg', 'mp4']:
            abr = f.get('abr') or tbr or 0
            ao.append((fid, f"Audio {ext} — {sz}", abr))
        elif has_v or has_a:
            label = f"{ext}"
            if h:
                label = f"{h}p {ext}"
            label += f" — {sz}"
            other.append((fid, label, tbr))

    va.sort(key=lambda x: -x[2])
    vo.sort(key=lambda x: -x[2])
    ao.sort(key=lambda x: -x[2])
    other.sort(key=lambda x: -x[2])

    result = []
    for lst, hdr in [
        (va, "── Wideo+Audio ──"),
        (vo if ffmpeg_ok else [], "── Wideo (do scalenia) ──"),
        (ao, "── Audio ──"),
        (other, "── Inne ──"),
    ]:
        if lst:
            for fid, lbl, _ in lst[:8]:
                result.append((fid, f"{hdr[3:-3]}: {lbl}"))

    return result, bool(ao)


# ─── Streamlit App ───────────────────────────────────────────────────

st.set_page_config(page_title="Video Downloader", page_icon="🎬", layout="centered")

# Dark theme tweaks
st.markdown("""
<style>
    .stApp { max-width: 800px; margin: 0 auto; }
    div[data-testid="stDownloadButton"] > button {
        background-color: #2e9bcc !important;
        color: white !important;
        font-weight: 600 !important;
    }
</style>
""", unsafe_allow_html=True)

st.title("🎬 Video Downloader")
st.caption(f"Pobieraj filmy z YouTube, Instagram, TikTok i innych  •  yt-dlp {YTDLP_VER}")

FFMPEG_OK = check_ffmpeg()
if not FFMPEG_OK:
    st.warning("⚠️ FFmpeg nie znaleziony — scalanie wideo+audio niedostępne")

# ── Session state init ──
for key, default in [
    ('info', None), ('analyzed', False), ('downloaded_file', None),
    ('downloaded_name', None), ('error', None), ('tmp_dir', None),
]:
    if key not in st.session_state:
        st.session_state[key] = default

# ── URL input ──
url = st.text_input("🔗 Link do wideo", placeholder="https://www.youtube.com/watch?v=...")

# ── Settings in expander ──
with st.expander("⚙️ Ustawienia", expanded=False):
    cookies_file = st.file_uploader(
        "🍪 Cookies (cookies.txt w formacie Netscape)",
        type=['txt'],
        help="Eksportuj z przeglądarki przez rozszerzenie 'Get cookies.txt LOCALLY'. "
             "Potrzebne do Instagram, Facebook i stron wymagających logowania."
    )
    if not FFMPEG_OK:
        st.info("Zainstaluj FFmpeg aby odblokować scalanie wideo+audio")

# Save cookies to temp file if uploaded
cookies_path = None
if cookies_file:
    if not st.session_state.tmp_dir:
        st.session_state.tmp_dir = tempfile.mkdtemp(prefix='vdl_')
    cookies_path = os.path.join(st.session_state.tmp_dir, 'cookies.txt')
    with open(cookies_path, 'wb') as f:
        f.write(cookies_file.getvalue())

# ── Analyze button ──
if st.button("🔍  Analizuj", type="primary", use_container_width=True, disabled=not url):
    st.session_state.info = None
    st.session_state.analyzed = False
    st.session_state.downloaded_file = None
    st.session_state.error = None

    if not st.session_state.tmp_dir:
        st.session_state.tmp_dir = tempfile.mkdtemp(prefix='vdl_')

    status_area = st.empty()

    try:
        def on_status(msg):
            status_area.info(f"⏳ {msg}")

        info = analyze_url(url, cookies_path, status_callback=on_status)
        st.session_state.info = info
        st.session_state.analyzed = True
        status_area.success("✅ Analiza zakończona")

    except Exception as e:
        err = str(e).split('\n')[0][:200]
        status_area.error(f"❌ {err}")
        st.session_state.error = err

# ── Display results ──
if st.session_state.analyzed and st.session_state.info:
    info = st.session_state.info

    st.divider()

    # Video info
    st.subheader(info.get('title', '?'))
    dur = format_time(info.get('duration'))
    upl = info.get('uploader') or info.get('channel') or '?'
    src = info.get('extractor', '?')
    st.caption(f"⏱️ {dur}  •  👤 {upl}  •  🌐 {src}")

    # Format selector
    formats_list, has_audio = parse_formats(info, FFMPEG_OK)

    col1, col2 = st.columns([3, 1])
    with col1:
        if formats_list:
            fmt_options = {lbl: fid for fid, lbl in formats_list}
            selected_label = st.selectbox(
                "Format",
                options=list(fmt_options.keys()),
                label_visibility="collapsed"
            )
            selected_fmt = fmt_options[selected_label]
        else:
            st.info("Brak formatów do wyboru — użyj przycisku poniżej")
            selected_fmt = None

    # Download buttons
    st.divider()
    c1, c2, c3 = st.columns(3)

    def do_download(fmt_str, merge_flag=False):
        """Execute download and store result in session state."""
        st.session_state.downloaded_file = None
        st.session_state.downloaded_name = None

        tmp = st.session_state.tmp_dir or tempfile.mkdtemp(prefix='vdl_')
        st.session_state.tmp_dir = tmp

        prog_bar = st.progress(0)
        status_text = st.empty()

        def on_progress(pct, msg):
            prog_bar.progress(min(pct, 100))
            status_text.text(msg)

        try:
            filepath = download_video(
                url, fmt_str, tmp, cookies_path, info,
                FFMPEG_OK, merge_flag, on_progress
            )
            prog_bar.progress(100)
            status_text.success(f"✅ Gotowe: {Path(filepath).name}")

            st.session_state.downloaded_file = filepath
            st.session_state.downloaded_name = Path(filepath).name

        except Exception as e:
            prog_bar.empty()
            status_text.error(f"❌ {str(e)[:200]}")

    with c1:
        if st.button("⬇ Najlepsza jakość", use_container_width=True, type="primary"):
            source = info.get('_source', '')
            if source in ('instaloader', 'scraper') or info.get('_has_scraped'):
                for f in info.get('formats', []):
                    if f.get('format_id', '').startswith('scraped_'):
                        do_download(f['format_id'])
                        break
                else:
                    do_download('best')
            else:
                fmt = 'bestvideo[height<=1080]+bestaudio/best' if FFMPEG_OK else 'best'
                do_download(fmt, merge=True)

    with c2:
        if st.button("⬇ Wybrany format", use_container_width=True,
                     disabled=not selected_fmt):
            if selected_fmt:
                do_download(selected_fmt)

    with c3:
        if st.button("🎵 Tylko audio", use_container_width=True,
                     disabled=not has_audio):
            do_download('bestaudio[ext=m4a]/bestaudio')

# ── Download button for completed file ──
if st.session_state.downloaded_file and os.path.exists(st.session_state.downloaded_file):
    st.divider()
    filepath = st.session_state.downloaded_file
    filename = st.session_state.downloaded_name

    file_size = os.path.getsize(filepath)
    st.info(f"📦 **{filename}** ({format_size(file_size)})")

    with open(filepath, 'rb') as f:
        st.download_button(
            label=f"💾 Pobierz plik: {filename}",
            data=f,
            file_name=filename,
            mime="video/mp4" if filename.endswith('.mp4') else "application/octet-stream",
            use_container_width=True,
        )
