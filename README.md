# tg-scraper

Telegram auto-poster para sa **https://www.hunkypinoy.com/** (WordPress REST API + Bunny Stream videos): kumukuha ng posts → pictures (JPEG, may watermark) + videos (MP4, may watermark) → ipinopost sa channel/group: **Title → isang album (pictures + videos)**.

## Ano ang kaya

- **Watermark**: `TG: @Hunkypinoytvv` (link: https://t.me/Hunkypinoytvv) sa baba (bottom-center) ng picture at video.
- **Order per post**: Title message (**bold** ang title + `TG: @Hunkypinoytvv` sa ilalim, link sa https://t.me/Hunkypinoytvv) → isang album: pictures (JPEG, Telegram photo) + videos (MP4, streamable) — max 10 items bawat album; kung lumampas, hatiin sa groups `(1/N)`.
- **Automatic**: bawat run, sini-scan ang page 1 ng hunkypinoy.com (WP REST `/wp-json/wp/v2/posts`), may bagong post → ipopost.
- **Old posts**: may backfill cursor na gumagalaw pababa ng pages, dahan-dahan dahil sa `max_posts_per_run` limit (default 3 posts/run) + `delay_between_posts` (25s).
- **Walang paulit-ulit**: SQLite `state/posts.db` (primary key `site + post_id`), plus duplicate-title check, plus tinitignan ang recent messages sa group (kung nandun na ang URL, skip).
- **Iisang site**: `hunkypinoy` lang sa `config.yaml` (`https://www.hunkypinoy.com`, `type: wordpress`). Ang videos ay mula sa Bunny Stream (`player.mediadelivery.net` iframes) → `playlist.m3u8` (AES-128 HLS) → ffmpeg → MP4 na may watermark.
- **Cloudflare**: `cloudflare: true` — direkta ang connection (walang proxy); nag-po-probe muna nang direkta, kung may challenge lang saka mag-so-solve gamit ang Camoufox.
- **Dry run**: `Actions → Run workflow → dry_run=true` (walang send; hindi nito kinakain ang queue o backfill cursor, kaya safe i-test bago ang tunay na run).

## Files

```
main.py
config.yaml
requirements.txt
tools/make_session.py     <- gumawa ng TG_SESSION (one-time, sa PC)
tools/list_dialogs.py     <- hanapin ang TG_GROUP_ID
state/posts.db            <- auto-gawa pag-first run, naka-commit pabalik
.github/workflows/scrape.yml
```

## Setup (GitHub)

1. Gumawa ng **Public** repo (hal. `tg-scraper`) → Create (huwag i-check ang "Add a README").
2. I-push ang folder na ito — naka-initialize na ito bilang git repo (`main`, may initial commit):

   ```powershell
   cd C:\temp\tg_scraper
   git remote add origin https://github.com/<GITHUB-USERNAME>/tg-scraper.git
   git push -u origin main
   ```

   (Sa unang push, magbubukas ng browser para sa GitHub sign-in.) Alternatibo kung ayaw mag-git: **Add file → Upload files** (isama ang `.github/workflows/scrape.yml`).
3. **Settings → Secrets and variables → Actions → New repository secret**:
   - `TG_API_ID`
   - `TG_API_HASH`
   - `TG_SESSION`
   - `TG_GROUP_ID` (o ilagay sa `config.yaml` → `telegram.group`)
4. **Settings → Actions → General → Workflow permissions → Read and write permissions → Save** (kailangan para makapag-commit ng `state/posts.db`).
5. **Actions → tg-scraper → Run workflow** → i-check ang `dry_run` → Run (scrape + watermark lang, walang send). Tingnan ang logs.
6. Pag OK, Run workflow ulit na hindi naka-check ang dry_run → magsisimula na ang posting.
7. Ang schedule (`*/5 * * * *`) ay automatic na tatakbo pagkatapos.

> Note: Kapag naka-set na ang 4 secrets, ang schedule mismo ang magsisimula ng live posting (max 3 posts/run).
> Kaya kung gusto mong i-test muna ang dry run, gawin ang step 5 bago i-add ang mga secrets.

## TG_SESSION — tips para hindi ma-flag / ma-revoke

- Ang `TG_SESSION` ay parang password: **gamitin lang sa GitHub Actions**. Huwag patakbuhin ang parehong session sa PC (hal. `tg_check_session.py`) habang naka-set din ito sa Actions — iba-ibang IP/location ang nakikita ng Telegram kaya nila ito ni-re-revoke (`SessionRevokedError` / `Hindi authorized ang TG_SESSION`).
- Kung kailangan mag-check locally, gumawa ng **hiwalay** na session (bagong login sa `tools/make_session.py`) — huwag ang production `TG_SESSION`.
- Pare-pareho ang device identity (`Desktop` / `Windows 10` / `5.5.0 x64`) sa `main.py`, `tools/make_session.py`, at `tools/list_dialogs.py`. Kung babaguhin, baguhin lahat (o via env `TG_DEVICE_MODEL`, `TG_SYSTEM_VERSION`, `TG_APP_VERSION`).
- Kapag "Hindi authorized ang TG_SESSION": revoked na ang session — gumawa ng bagong session (`python tools/make_session.py` sa PC) at i-update ang `TG_SESSION` secret sa GitHub.

## Kunin ang TG_GROUP_ID (one-time, sa PC)

```powershell
cd C:\temp\tg_tools
$env:TG_API_ID="31222609"
$env:TG_API_HASH="<ang 32-char api_hash mo>"
python list_dialogs.py
```

Ang `session.txt` sa parehong folder ay awtomatikong gagamitin. Yung `-100…` na ID ang `TG_GROUP_ID`.
Shortcut (walang script): sa Telegram Desktop, i-copy ang message link ng isang post sa group
(`https://t.me/c/1234567890/55`) → ang group ID ay `-1001234567890`.

Para kopyahin ang session para sa `TG_SESSION` secret (hindi lumalabas sa screen):

```powershell
Get-Content C:\temp\tg_tools\session.txt -Raw | Set-Clipboard
```

## Mga dapat i-tune sa `config.yaml`

| Setting | Default | Meaning |
|---|---|---|
| `run.max_posts_per_run` | 3 | ilang post bawat run (limit para hindi spam) |
| `run.backfill_pages_per_run` | 1 | ilang lumang page ang scan bawat run bawat site |
| `run.queue_limit` | 1500 | max pending posts sa DB |
| `run.time_budget_minutes` | 40 | humihinto nang maayos bago ang 55-min job timeout (0 = walang limit) |
| `telegram.delay_between_posts` | 25 | seconds bawat post |
| `media.max_video_seconds` | 0 | 0 = buong video; hal. 300 = 5 min cap |
| `media.video_crf` | 18 | 18 = visually lossless; 16 = mas mataas |
| `media.image_mode` | jpeg | `jpeg` = Telegram photo, kasama sa iisang album; `png` = document, hiwalay |
| `media.image_quality` | 90 | JPEG quality (50–95) |

## Target site

```yaml
sites:
  - name: hunkypinoy
    base_url: https://www.hunkypinoy.com
    type: wordpress
    cloudflare: true
```

- **Posts**: WordPress REST API — `/wp-json/wp/v2/posts` at `/wp-json/wp/v2/posts/{id}` (plus `/wp-json/wp/v2/media/{id}` para sa featured image).
- **Pictures**: `<img>` sa content (blogger.googleusercontent.com) at featured media.
- **Videos**: `<iframe src="https://player.mediadelivery.net/embed/679435/<guid>">` → hinahanap ang `https://vz-*.b-cdn.net/<guid>/playlist.m3u8` sa embed page → ffmpeg (may `-referer` at HLS compat options) → MP4 na may watermark.
- Walang ibang website sa config; kung magpalit ng target, palitan lang ang entry sa `sites:` (at siguraduhing supported ang media structure).
