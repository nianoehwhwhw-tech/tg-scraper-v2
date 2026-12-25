const OWNER = "nianoehwhwhw-tech";
const REPO = "tg-scraper-v2";
const WORKFLOW = "scrape.yml";
const REF = "render-test";

async function githubRequest(path, env, options = {}) {
  if (!env.GITHUB_TOKEN) throw new Error("Missing GITHUB_TOKEN secret");
  return fetch("https://api.github.com" + path, {
    ...options,
    headers: {
      Accept: "application/vnd.github+json",
      Authorization: "Bearer " + env.GITHUB_TOKEN,
      "X-GitHub-Api-Version": "2022-11-28",
      ...(options.headers || {})
    }
  });
}

async function sendTelegram(env, text) {
  if (!env.TELEGRAM_BOT_TOKEN || !env.ADMIN_CHAT_ID) return;
  await fetch("https://api.telegram.org/bot" + env.TELEGRAM_BOT_TOKEN + "/sendMessage", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ chat_id: env.ADMIN_CHAT_ID, text })
  });
}

async function getRecentRuns(env) {
  const res = await githubRequest(
    "/repos/" + OWNER + "/" + REPO + "/actions/workflows/" + WORKFLOW + "/runs?branch=" + REF + "&per_page=10",
    env
  );
  if (!res.ok) throw new Error("GitHub runs API returned HTTP " + res.status);
  const data = await res.json();
  return data.workflow_runs || [];
}

async function dispatchScraper(env, source) {
  if (!env.GITHUB_TOKEN) throw new Error("Missing GITHUB_TOKEN secret");
  const runs = await getRecentRuns(env);
  const active = runs.find(run => run.status === "queued" || run.status === "in_progress");
  if (active) {
    return { ok: true, skipped: true, message: "May tumatakbong scraper run na.", run_id: active.id };
  }

  const res = await githubRequest(
    "/repos/" + OWNER + "/" + REPO + "/actions/workflows/" + WORKFLOW + "/dispatches",
    env,
    {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        ref: REF,
        inputs: {
          dry_run: "false",
          approve_live_send: "true",
          max_posts: "1"
        }
      })
    }
  );
  if (res.status !== 204) {
    const detail = await res.text();
    throw new Error("GitHub dispatch failed: HTTP " + res.status + " " + detail.slice(0, 300));
  }
  return { ok: true, skipped: false, message: "Na-trigger ang live workflow_dispatch (maximum 1 post).", source };
}

async function statusText(env) {
  const runs = await getRecentRuns(env);
  const run = runs.find(r => r.path === ".github/workflows/" + WORKFLOW) || runs[0];
  if (!run) return "Wala pang GitHub Actions run na nakita.";
  return "Latest run #" + run.run_number + "\nEvent: " + run.event +
    "\nStatus: " + run.status + (run.conclusion ? " / " + run.conclusion : "") +
    "\nBranch: " + run.head_branch +
    "\n" + run.html_url;
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    if (request.method === "GET" && url.pathname === "/health") {
      return Response.json({ ok: true, service: "tg-scraper-scheduler", mode: "live-hourly-max-1" });
    }

    if (request.method === "POST" && url.pathname === "/telegram/webhook") {
      const supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token") || "";
      if (!env.TELEGRAM_WEBHOOK_SECRET || supplied !== env.TELEGRAM_WEBHOOK_SECRET) {
        return new Response("Unauthorized", { status: 401 });
      }

      const update = await request.json();
      const message = update.message || update.edited_message;
      if (!message || !message.chat || String(message.chat.id) !== String(env.ADMIN_CHAT_ID)) {
        return new Response("OK");
      }

      const command = String(message.text || "").trim().split(/\s+/)[0].split("@")[0].toLowerCase();
      try {
        if (command === "/run") {
          const result = await dispatchScraper(env, "telegram_command");
          await sendTelegram(env, result.skipped
            ? result.message + " Run ID: " + result.run_id
            : "Manual live run accepted. Maximum 1 post; GitHub Local Bot API guards still apply.");
        } else if (command === "/status") {
          await sendTelegram(env, await statusText(env));
        } else if (command === "/help" || command === "/start") {
          await sendTelegram(env, "TG Scraper Scheduler\n/run - manual live trigger (max 1 post)\n/status - latest GitHub Actions status\n/help - commands\n\nAutomatic schedule: 1 live post maximum per hour.");
        }
      } catch (error) {
        await sendTelegram(env, "Scheduler error: " + error.message);
      }
      return new Response("OK");
    }

    return new Response("Not found", { status: 404 });
  },

  async scheduled(controller, env, ctx) {
    ctx.waitUntil((async () => {
      try {
        const result = await dispatchScraper(env, "cloudflare_cron");
        await sendTelegram(env, result.skipped
          ? "Scheduled check: may active run, hindi nag-dispatch."
          : "Scheduled live trigger sent to GitHub Actions (max 1 post).");
        console.log(JSON.stringify({ event: "scheduled_dispatch", ...result }));
      } catch (error) {
        console.error("Scheduled dispatch failed:", error.message);
        await sendTelegram(env, "Scheduled trigger failed: " + error.message);
      }
    })());
  }
};