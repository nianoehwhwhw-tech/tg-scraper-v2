# tg-scraper

Telegram auto-poster para sa WordPress site. Kumukuha ng posts at media mula sa WordPress REST API, nagpo-process ng images/videos, at nagpapadala sa Telegram gamit ang Bot API.

## Telegram connection

- Walang TG_SESSION / Telethon dependency sa scraper.
- BOT_TOKEN ang ginagamit sa pag-post.
- TG_GROUP_ID o TG_CHAT_ID ang destination; dapat administrator ang bot.
- TG_API_ID at TG_API_HASH ay kailangan pa rin ng Local Bot API Server container sa GitHub Actions. Hindi ito user-account session.
- Scheduled workflow: bawat 2 oras, 10 minuto past (10 */2 * * *).
- Ang Local Bot API server ay tumatakbo sa GitHub Actions runner at ang encrypted server state ay naka-save sa bot-api-state branch.

## Duplicate protection at recovery

- SQLite state/posts.db ang source of truth: unique site + post_id, title hashes, at per-message send steps.
- Hindi nagbabasa ng Telegram channel history. Ang Bot API ay hindi nagbibigay ng arbitrary history scan.
- Kapag confirmed na ang send, nai-save ang Telegram message_id sa database.
- Kapag hindi tiyak kung tinanggap ng Telegram ang isang send (hal. naputol ang network habang nagpapadala), ilalagay ang post sa uncertain at hindi ito awtomatikong ire-resend. Kailangan itong i-reconcile nang mano-mano para maiwasan ang duplicate.
- Ang mga lumang Telegram post na wala sa kasalukuyang database ay hindi awtomatikong makikita. Panatilihin ang state/posts.db at huwag burahin o palitan ito.

## GitHub Actions secrets

Sa Settings → Secrets and variables → Actions, kailangan ang:

- BOT_TOKEN
- TG_GROUP_ID (o TG_CHAT_ID)
- TG_API_ID
- TG_API_HASH

Ang TG_API_ID at TG_API_HASH ay para lamang sa Local Bot API Server; hindi na kailangan ng TG_SESSION.

## Workflow safety

- Mag-test muna gamit ang workflow_dispatch at dry_run=true; hindi ito magpo-post.
- Ang scheduled workflow ay naka-configure para sa live posting kapag enabled ang Local Bot API live guards.
- Huwag magpatakbo ng manual live run nang walang malinaw na approval.
- Ang database state ay kino-commit pabalik sa render-test; ang main branch ay hindi dapat galawin.

## Files

main.py
config.yaml
requirements.txt
state/posts.db
.github/workflows/scrape.yml

## Queue behavior

- New posts ang inuuna bago ang old backfill.
- Ang unique source post ID ang pumipigil sa pag-enqueue ng parehong source item nang paulit-ulit.
- Ang run.max_posts_per_run ang naglilimita sa successful posts kada run.
- Ang backfill cursor ay naka-save sa SQLite para magpatuloy sa susunod na schedule.
