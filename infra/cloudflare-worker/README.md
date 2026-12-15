# yFinancial Cloudflare 排程与缺报检查

Worker 在台湾交易日通过 GitHub REST API 触发盘前和盘后工作流，并在各自截止时间独立检查 `main` 上的日报归档。触发失败、缺报、检查失败或工作日缺少当年交易日历时，Worker 会发送 Discord 告警。四条规则需要 Cloudflare 账户有四个可用 Cron Trigger 名额。 [Cloudflare Workers 配额](https://developers.cloudflare.com/workers/platform/limits/)

| 周一至周五台北时间（UTC+8） | Cloudflare UTC Cron | 操作 |
| --- | --- | --- |
| 07:20 | `20 23 * * SUN-THU` | 触发 `premarket.yml` |
| 07:35 | `35 23 * * SUN-THU` | 检查盘前归档 |
| 16:25 | `25 8 * * MON-FRI` | 触发 `postmarket.yml` |
| 16:45 | `45 8 * * MON-FRI` | 检查盘后归档 |

盘前两条规则在 UTC 前一天触发。交易日期按计划触发时间换算为台北日期，再传入 GitHub 的 `date` 参数。归档路径为 `reports/YYYY/MM/YYYY-MM-DD-{premarket,postmarket}.md`。星期六、星期日和台湾休市日会跳过检查与触发。

## 配置 GitHub 和 Discord

1. 在 GitHub 创建 Fine-grained personal access token。将 **Resource owner** 设为 `HuskyGin`，**Repository access** 选择 **Only select repositories**，仅授权 `yFinancial`。
2. 在 **Repository permissions** 中将 **Actions** 设为 **Read and write**（`actions:write`），用于触发工作流。将 **Contents** 设为 **Read-only**（`contents:read`），用于检查归档。记下 PAT 到期日，并在到期前更新 Cloudflare Secret。 [GitHub 工作流接口](https://docs.github.com/en/rest/actions/workflows?apiVersion=2022-11-28#create-a-workflow-dispatch-event) · [GitHub 仓库内容接口](https://docs.github.com/en/rest/repos/contents?apiVersion=2022-11-28#get-repository-content)
3. 在 Discord 告警频道的 **编辑频道 → 整合 → Webhook** 中创建 Webhook 并复制 URL。将 PAT 和 Webhook URL 仅通过 Wrangler 的交互提示写入 Cloudflare Secrets。 [Discord Webhook 文档](https://docs.discord.com/developers/resources/webhook) · [Cloudflare Secrets 文档](https://developers.cloudflare.com/workers/configuration/secrets/)

## 测试与部署

准备 Node.js LTS 和 npm，从仓库根目录使用 PowerShell 执行以下命令。离线测试使用 Node.js 内置测试模块，无需安装项目依赖。首次部署安排在四个触发时段之外，给写入两个 Secret 留出时间。 [Wrangler 环境要求](https://developers.cloudflare.com/workers/wrangler/install-and-update/)

```powershell
Set-Location infra/cloudflare-worker
node --test test/index.test.mjs
npx wrangler login
npx wrangler deploy
npx wrangler secret put DISCORD_WEBHOOK_URL
npx wrangler secret put GITHUB_TOKEN
```

`wrangler.toml` 中的 `GITHUB_OWNER`、`GITHUB_REPO` 和 `GITHUB_REF` 是非机密配置。`wrangler secret put` 会立即部署含新 Secret 的版本。轮换时只需执行要更新的那条命令。 [Cloudflare Secrets 文档](https://developers.cloudflare.com/workers/configuration/secrets/#adding-secrets-to-your-project)

## 上线验收与切换 GitHub 原生排程

1. 访问部署成功时 Wrangler 显示的 Worker URL 加 `/health`，确认 `GET` 返回 HTTP 200 和 `{"ok":true,"service":"yfinancial-scheduler"}`。这个请求只检查 Worker 的 HTTP 入口。
2. 在 Cloudflare 控制台确认四条 Cron Trigger 已启用，并预留最多 15 分钟传播时间。用 `npx wrangler tail` 查看实时运行摘要。 [Cloudflare Cron 文档](https://developers.cloudflare.com/workers/configuration/cron-triggers/#2-update-configuration) · [Cloudflare 实时日志](https://developers.cloudflare.com/workers/observability/logs/real-time-logs/)
3. 在一个完整交易日核对两次 `triggered` 摘要、GitHub Actions 的 `workflow_dispatch` 运行记录及台北日期，再核对两次 `archived` 摘要和 `main` 上日期对应的文件。归档正常时，Discord 应无 Worker 告警。如果有告警，用消息中的 Actions 链接和归档路径定位问题。如果日志显示 Discord 发送失败，先检查 Webhook 和频道。
4. 通过上线验收后，在单独的变更中移除两个 GitHub workflow 的原生 `schedule`，保留 `workflow_dispatch`。切换后再观察一个完整交易日，确认两次触发、两份归档和两次检查。

## 维护交易日历

新增年份时，同步更新仓库的 `config/thresholds.yaml` 和 Worker 的 `src/taiwan_calendar.js`，通过离线日历比对测试后重新部署。遇到缺少日历的年份，Worker 会暂停工作日操作并在 Discord 提醒维护人。
