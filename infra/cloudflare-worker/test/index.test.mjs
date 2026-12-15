import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import worker, { runScheduled } from "../src/index.js";
import { TAIWAN_HOLIDAYS, taipeiTradeDate } from "../src/taiwan_calendar.js";

const ENV = {
  GITHUB_OWNER: "HuskyGin",
  GITHUB_REPO: "yFinancial",
  GITHUB_TOKEN: "unit-test-token-marker",
  DISCORD_WEBHOOK_URL: "https://discord.invalid/api/webhooks/1/unit-test-webhook-marker",
};
const API_URL = "https://api.github.com/repos/HuskyGin/yFinancial";
const ACTIONS_URL = "https://github.com/HuskyGin/yFinancial/actions";
const PRE_TRIGGER = "20 23 * * SUN-THU";
const PRE_WATCHDOG = "35 23 * * SUN-THU";
const POST_TRIGGER = "25 8 * * MON-FRI";
const POST_WATCHDOG = "45 8 * * MON-FRI";

function event(cron, scheduledTime) {
  return { cron, scheduledTime: Date.parse(scheduledTime) };
}

const PRE_EVENT = event(PRE_TRIGGER, "2026-12-13T23:20:00Z");
const WATCHDOG_EVENT = event(POST_WATCHDOG, "2026-12-18T08:45:00Z");
const PRE_DISPATCH_URL = `${API_URL}/actions/workflows/premarket.yml/dispatches`;
const POST_REPORT = "reports/2026/12/2026-12-18-postmarket.md";
const POST_CONTENTS_URL = `${API_URL}/contents/${POST_REPORT}?ref=main`;

function fakeFetch(...replies) {
  const calls = [];
  return {
    calls,
    async fetch(url, options) {
      const reply = replies[calls.length];
      calls.push({ url, options });
      if (reply instanceof Error) throw reply;
      return reply;
    },
  };
}

function alertContent(call) {
  assert.equal(call.url, `${ENV.DISCORD_WEBHOOK_URL}?wait=true`);
  assert.equal(call.options.method, "POST");
  assert.equal(call.options.headers["Content-Type"], "application/json");
  assert.equal(call.options.redirect, "manual");
  assert.equal(call.options.headers.Authorization, undefined);
  const body = JSON.parse(call.options.body);
  assert.deepEqual(body.allowed_mentions, { parse: [] });
  return body.content;
}

function assertNoSecrets(value) {
  const text = JSON.stringify(value);
  assert.ok(!text.includes(ENV.GITHUB_TOKEN));
  assert.ok(!text.includes(ENV.DISCORD_WEBHOOK_URL));
  assert.ok(!text.includes("unit-test-webhook-marker"));
}

test("the Worker holiday lists exactly match config/thresholds.yaml", () => {
  const yaml = readFileSync(new URL("../../../config/thresholds.yaml", import.meta.url), "utf8");
  // These fields are block sequences of quoted ISO dates. Reject unexpected entries.
  const expected = Object.fromEntries(
    [...yaml.matchAll(/^taiwan_holidays_(\d{4}):\s*\r?\n((?:[ \t]+[^\r\n]+\r?\n)+)/gm)]
      .map(([, year, lines]) => [year, lines.trimEnd().split(/\r?\n/).map((line) => {
        const match = /^\s*-\s+"(\d{4}-\d{2}-\d{2})"\s*$/.exec(line);
        assert.ok(match, `Unexpected holiday entry: ${line}`);
        return match[1];
      })]),
  );
  assert.ok(expected["2026"].length > 0);
  assert.ok(expected["2027"].length > 0);
  assert.deepEqual(TAIWAN_HOLIDAYS, expected);
});

test("Wrangler config contains exactly the four Cloudflare cron expressions", () => {
  const toml = readFileSync(new URL("../wrangler.toml", import.meta.url), "utf8");
  const crons = toml.match(/^crons\s*=\s*\[([^\]]*)\]/m);
  assert.ok(crons);
  assert.deepEqual([...crons[1].matchAll(/"([^"]+)"/g)].map(([, cron]) => cron), [
    PRE_TRIGGER, PRE_WATCHDOG, POST_TRIGGER, POST_WATCHDOG,
  ]);
});

test("Taipei trade dates roll over at 16:00 UTC, including the year boundary", () => {
  assert.equal(taipeiTradeDate(Date.parse("2026-12-31T15:59:59Z")), "2026-12-31");
  assert.equal(taipeiTradeDate(Date.parse("2026-12-31T16:00:00Z")), "2027-01-01");
});

test("a missing scheduled time falls back to Date.now()", async (t) => {
  t.mock.method(Date, "now", () => PRE_EVENT.scheduledTime);
  const stub = fakeFetch(new Response(null, { status: 204 }));
  const result = await runScheduled({ cron: PRE_TRIGGER }, ENV, stub.fetch);
  assert.equal(result.tradeDate, "2026-12-14");
  assert.equal(result.outcome, "triggered");
});

for (const [label, timestamp, reason] of [
  ["Taipei Saturday reached from UTC Friday", "2026-12-18T23:20:00Z", "weekend"],
  ["Taipei Sunday", "2026-12-20T08:25:00Z", "weekend"],
  ["2026 Taiwan holiday", "2026-12-24T23:20:00Z", "holiday"],
  ["2027 Taiwan holiday reached from the previous UTC year", "2026-12-31T23:20:00Z", "holiday"],
]) {
  test(`skips ${label} without making any requests`, async () => {
    const stub = fakeFetch();
    const result = await runScheduled(event(PRE_TRIGGER, timestamp), ENV, stub.fetch);
    assert.equal(result.outcome, "skipped");
    assert.equal(result.reason, reason);
    assert.equal(stub.calls.length, 0);
  });
}

test("an unrecognized cron has no side effects", async () => {
  const stub = fakeFetch();
  assert.deepEqual(await runScheduled({ cron: "0 0 * * *" }, ENV, stub.fetch), {
    outcome: "skipped", reason: "unknown-cron",
  });
  assert.equal(stub.calls.length, 0);
});

test("an unknown calendar year alerts Discord and never contacts GitHub", async () => {
  const stub = fakeFetch(new Response(null, { status: 200 }));
  const result = await runScheduled(event(PRE_WATCHDOG, "2028-01-02T23:35:00Z"), ENV, stub.fetch);
  assert.equal(result.tradeDate, "2028-01-03");
  assert.equal(result.outcome, "unknown-year");
  assert.equal(stub.calls.length, 1);
  const content = alertContent(stub.calls[0]);
  assert.match(content, /2028-01-03 premarket/);
  assert.match(content, /请更新 2028 年台湾休市日历/);
});

for (const [scheduled, mode, action, date, url, httpStatus] of [
  [PRE_EVENT, "premarket", "trigger", "2026-12-14", PRE_DISPATCH_URL, 204],
  [event(PRE_WATCHDOG, "2026-12-13T23:35:00Z"), "premarket", "watchdog", "2026-12-14",
    `${API_URL}/contents/reports/2026/12/2026-12-14-premarket.md?ref=main`, 200],
  [event(POST_TRIGGER, "2026-12-18T08:25:00Z"), "postmarket", "trigger", "2026-12-18",
    `${API_URL}/actions/workflows/postmarket.yml/dispatches`, 200],
  [WATCHDOG_EVENT, "postmarket", "watchdog", "2026-12-18", POST_CONTENTS_URL, 200],
]) {
  test(`${scheduled.cron} runs the ${mode} ${action} and stays quiet on success`, async () => {
    const stub = fakeFetch(new Response(null, { status: httpStatus }));
    const result = await runScheduled(scheduled, ENV, stub.fetch);
    assert.equal(result.mode, mode);
    assert.equal(result.action, action);
    assert.equal(result.tradeDate, date);
    assert.equal(result.httpStatus, httpStatus);
    assert.equal(stub.calls.length, 1);
    const call = stub.calls[0];
    assert.equal(call.url, url);
    assert.equal(call.options.headers.Authorization, `Bearer ${ENV.GITHUB_TOKEN}`);
    assert.equal(call.options.headers.Accept, "application/vnd.github+json");
    assert.equal(call.options.headers["X-GitHub-Api-Version"], "2022-11-28");
    assert.equal(call.options.headers["User-Agent"], "yFinancial-CF-Scheduler/1.0");
    assert.equal(call.options.redirect, "manual");
    if (action === "trigger") {
      assert.equal(result.outcome, "triggered");
      assert.equal(call.options.method, "POST");
      assert.equal(call.options.headers["Content-Type"], "application/json");
      assert.deepEqual(JSON.parse(call.options.body), { ref: "main", inputs: { date } });
    } else {
      assert.equal(result.outcome, "archived");
      assert.equal(call.options.method, "GET");
      assert.equal(call.options.cache, "no-store");
    }
  });
}

test("the dispatch body and watchdog query use the configured ref", async () => {
  const env = { ...ENV, GITHUB_REF: "preview/cloudflare-worker" };
  const stub = fakeFetch(new Response(null, { status: 204 }), new Response(null, { status: 200 }));
  await runScheduled(PRE_EVENT, env, stub.fetch);
  await runScheduled(WATCHDOG_EVENT, env, stub.fetch);
  assert.equal(JSON.parse(stub.calls[0].options.body).ref, env.GITHUB_REF);
  assert.equal(stub.calls[1].url, `${API_URL}/contents/${POST_REPORT}?ref=preview%2Fcloudflare-worker`);
});

const PROVIDER_ERROR_TEXT = `Untrusted error ${ENV.GITHUB_TOKEN} ${ENV.DISCORD_WEBHOOK_URL}`;

for (const [label, reply, error] of [
  ["HTTP 401", new Response(PROVIDER_ERROR_TEXT, { status: 401 }), /HTTP 401/],
  ["HTTP 500", new Response(PROVIDER_ERROR_TEXT, { status: 500 }), /HTTP 500/],
  ["a network error", new Error(PROVIDER_ERROR_TEXT), /网络请求失败或超时/],
]) {
  test(`dispatch failure on ${label} sends a sanitized Discord alert`, async () => {
    const stub = fakeFetch(reply, new Response(null, { status: 200 }));
    const result = await runScheduled(PRE_EVENT, ENV, stub.fetch);
    assert.equal(result.outcome, "github-error");
    assert.equal(result.alert.ok, true);
    assert.equal(stub.calls.length, 2);
    const content = alertContent(stub.calls[1]);
    assert.match(content, /工作流触发失败｜2026-12-14 premarket\.yml/);
    assert.match(content, error);
    assert.ok(content.includes(ACTIONS_URL));
    assertNoSecrets([content, result]);
  });
}

for (const scheduled of [PRE_EVENT, WATCHDOG_EVENT]) {
  test(`${scheduled.cron} alerts immediately when the GitHub token is missing`, async () => {
    const stub = fakeFetch(new Response(null, { status: 200 }));
    const result = await runScheduled(scheduled, { ...ENV, GITHUB_TOKEN: undefined }, stub.fetch);
    assert.equal(result.outcome, "github-error");
    assert.equal(stub.calls.length, 1);
    const content = alertContent(stub.calls[0]);
    assert.match(content, /缺少 GITHUB_TOKEN/);
    assert.ok(content.includes(ACTIONS_URL));
    assertNoSecrets([content, result]);
  });
}

test("the watchdog sends a missing-report alert on 404", async () => {
  const stub = fakeFetch(new Response(null, { status: 404 }), new Response(null, { status: 200 }));
  const result = await runScheduled(WATCHDOG_EVENT, ENV, stub.fetch);
  assert.equal(result.outcome, "missing-report");
  assert.equal(result.path, POST_REPORT);
  assert.equal(stub.calls.length, 2);
  const content = alertContent(stub.calls[1]);
  assert.match(content, /⚠️ yFinancial 缺報提醒｜2026-12-18 postmarket/);
  assert.ok(content.includes(POST_REPORT));
  assert.match(content, /可能原因/);
  assert.ok(content.includes(ACTIONS_URL));
  assertNoSecrets([content, result]);
});

for (const [label, reply, error] of [
  ["HTTP 401", new Response(PROVIDER_ERROR_TEXT, { status: 401 }), /HTTP 401/],
  ["HTTP 403", new Response(PROVIDER_ERROR_TEXT, { status: 403 }), /HTTP 403/],
  ["HTTP 500", new Response(PROVIDER_ERROR_TEXT, { status: 500 }), /HTTP 500/],
  ["a network error", new Error(PROVIDER_ERROR_TEXT), /网络请求失败或超时/],
]) {
  test(`watchdog check failure on ${label} sends a sanitized Discord alert`, async () => {
    const stub = fakeFetch(reply, new Response(null, { status: 200 }));
    const result = await runScheduled(WATCHDOG_EVENT, ENV, stub.fetch);
    assert.equal(result.outcome, "github-error");
    assert.equal(stub.calls.length, 2);
    const content = alertContent(stub.calls[1]);
    assert.match(content, /归档检查失败｜2026-12-18 postmarket/);
    assert.match(content, error);
    assert.ok(content.includes(POST_REPORT));
    assert.ok(content.includes(ACTIONS_URL));
    assertNoSecrets([content, result]);
  });
}

test("the scheduled entry point logs a failed Discord delivery without exposing secrets", async (t) => {
  const stub = fakeFetch(new Response(null, { status: 401 }), new Error(PROVIDER_ERROR_TEXT));
  t.mock.method(globalThis, "fetch", stub.fetch);
  const log = t.mock.method(console, "error", () => {});
  const result = await worker.scheduled(PRE_EVENT, ENV);
  assert.equal(result.alert.ok, false);
  assert.equal(stub.calls.length, 2);
  assert.equal(log.mock.callCount(), 1);
  assertNoSecrets([result, log.mock.calls[0].arguments]);
});

test("GET /health returns service JSON", async () => {
  const result = await worker.fetch(new Request("https://worker.invalid/health"));
  assert.equal(result.status, 200);
  assert.match(result.headers.get("Content-Type"), /^application\/json/);
  assert.deepEqual(await result.json(), { ok: true, service: "yfinancial-scheduler" });
});

test("all other HTTP routes and methods return 404 without dispatching", async (t) => {
  const stub = fakeFetch();
  t.mock.method(globalThis, "fetch", stub.fetch);
  for (const [method, path] of [["GET", "/"], ["GET", "/trigger"], ["GET", "/__scheduled"],
    ["POST", "/health"], ["HEAD", "/health"], ["POST", "/trigger"]]) {
    const result = await worker.fetch(new Request(`https://worker.invalid${path}`, { method }));
    assert.equal(result.status, 404);
  }
  assert.equal(stub.calls.length, 0);
});
