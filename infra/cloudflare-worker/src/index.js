import { taipeiTradeDate, tradingDayStatus } from "./taiwan_calendar.js";

const CRON_JOBS = new Map([
  ["20 23 * * SUN-THU", { mode: "premarket", action: "trigger" }],
  ["35 23 * * SUN-THU", { mode: "premarket", action: "watchdog" }],
  ["25 8 * * MON-FRI", { mode: "postmarket", action: "trigger" }],
  ["45 8 * * MON-FRI", { mode: "postmarket", action: "watchdog" }],
]);

const REQUEST_TIMEOUT_MS = 10_000;

export function reportPath(tradeDate, mode) {
  const [year, month] = tradeDate.split("-");
  return `reports/${year}/${month}/${tradeDate}-${mode}.md`;
}

async function requestGitHub(env, outboundFetch, url, options) {
  if (!env.GITHUB_TOKEN) return { error: "缺少 GITHUB_TOKEN" };

  try {
    const response = await outboundFetch(url, {
      ...options,
      headers: {
        Authorization: `Bearer ${env.GITHUB_TOKEN}`,
        Accept: "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "yFinancial-CF-Scheduler/1.0",
        ...options.headers,
      },
      redirect: "manual",
      signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
    });
    return { httpStatus: response.status };
  } catch {
    // Provider responses and transport exceptions can contain credentials.
    return { error: "GitHub API 网络请求失败或超时" };
  }
}

async function notifyDiscord(env, outboundFetch, content) {
  if (!env.DISCORD_WEBHOOK_URL) return { ok: false, error: "缺少 DISCORD_WEBHOOK_URL" };

  try {
    const webhook = new URL(env.DISCORD_WEBHOOK_URL);
    webhook.searchParams.set("wait", "true");
    const response = await outboundFetch(webhook.href, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ content, allowed_mentions: { parse: [] } }),
      redirect: "manual",
      signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
    });
    return { ok: response.ok, httpStatus: response.status };
  } catch {
    return { ok: false, error: "Discord Webhook 请求失败或超时" };
  }
}

function failureMessage(result) {
  return result.error ?? `HTTP ${result.httpStatus}`;
}

async function dispatchReport(env, outboundFetch, { mode, tradeDate, repoPath, ref, actionsUrl }) {
  const workflow = `${mode}.yml`;
  const url = `https://api.github.com/repos/${repoPath}/actions/workflows/${workflow}/dispatches`;
  const result = await requestGitHub(env, outboundFetch, url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ref, inputs: { date: tradeDate } }),
  });
  if (result.httpStatus >= 200 && result.httpStatus < 300) {
    return { outcome: "triggered", ...result };
  }

  const alert = await notifyDiscord(env, outboundFetch, [
    `⚠️ yFinancial 工作流触发失败｜${tradeDate} ${workflow}`,
    `原因：${failureMessage(result)}`,
    actionsUrl,
  ].join("\n"));
  return { outcome: "github-error", ...result, alert };
}

async function checkArchive(env, outboundFetch, { mode, tradeDate, repoPath, ref, actionsUrl }) {
  const path = reportPath(tradeDate, mode);
  const url = `https://api.github.com/repos/${repoPath}/contents/${path}?ref=${encodeURIComponent(ref)}`;
  const result = await requestGitHub(env, outboundFetch, url, { method: "GET", cache: "no-store" });
  if (result.httpStatus === 200) return { outcome: "archived", path, ...result };

  if (result.httpStatus === 404) {
    const alert = await notifyDiscord(env, outboundFetch, [
      `⚠️ yFinancial 缺報提醒｜${tradeDate} ${mode}`,
      `预期归档：${path}`,
      "可能原因：工作流仍在排队、运行失败或归档提交失败。",
      actionsUrl,
    ].join("\n"));
    return { outcome: "missing-report", path, ...result, alert };
  }

  const alert = await notifyDiscord(env, outboundFetch, [
    `⚠️ yFinancial 归档检查失败｜${tradeDate} ${mode}`,
    `预期归档：${path}`,
    `原因：${failureMessage(result)}。请检查 PAT 有效期、仓库权限和 GitHub API 状态。`,
    actionsUrl,
  ].join("\n"));
  return { outcome: "github-error", path, ...result, alert };
}

export async function runScheduled(event, env, outboundFetch = globalThis.fetch) {
  const job = CRON_JOBS.get(event.cron);
  if (!job) return { outcome: "skipped", reason: "unknown-cron" };

  const tradeDate = taipeiTradeDate(event.scheduledTime ?? Date.now());
  const summary = { ...job, tradeDate };
  const tradingStatus = tradingDayStatus(tradeDate);
  if (tradingStatus === "weekend" || tradingStatus === "holiday") {
    return { ...summary, outcome: "skipped", reason: tradingStatus };
  }
  if (tradingStatus === "unknown-year") {
    const alert = await notifyDiscord(env, outboundFetch, [
      `⚠️ yFinancial 台湾交易日历缺失｜${tradeDate} ${job.mode}`,
      `请更新 ${tradeDate.slice(0, 4)} 年台湾休市日历。此次排程已暂停。`,
    ].join("\n"));
    return { ...summary, outcome: "unknown-year", alert };
  }

  const repoPath = `${encodeURIComponent(env.GITHUB_OWNER)}/${encodeURIComponent(env.GITHUB_REPO)}`;
  const details = {
    ...summary,
    repoPath,
    ref: env.GITHUB_REF || "main",
    actionsUrl: `https://github.com/${repoPath}/actions`,
  };
  const runJob = job.action === "trigger" ? dispatchReport : checkArchive;
  const result = await runJob(env, outboundFetch, details);
  return { ...summary, ...result };
}

export default {
  fetch(request) {
    if (request.method === "GET" && new URL(request.url).pathname === "/health") {
      return Response.json({ ok: true, service: "yfinancial-scheduler" });
    }
    return new Response("Not Found", { status: 404 });
  },

  async scheduled(event, env) {
    const summary = await runScheduled(event, env);
    if (summary.alert && !summary.alert.ok) {
      console.error("yFinancial Discord 告警发送失败", summary);
    } else {
      console.log("yFinancial 排程结果", summary);
    }
    return summary;
  },
};
