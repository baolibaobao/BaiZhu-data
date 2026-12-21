# BaiZhu-data

BaiZhu（白竹）TFT 对局助手的**公开数据仓库**。GitHub Actions 在 GitHub 出口顺序抓取多个阵容/海克斯数据源，校验后提交为静态 JSON；客户端以后只需要从本仓库（raw / jsDelivr）拉取，不再由本地直连上游。

## 数据源（全部阵容源一并抓取）

| 源 | 端点 | 方法 | 归一化产物 |
|---|---|---|---|
| DataTFT | `https://api.datatft.com/team/rank` | POST `{"season":"19"}` | `data/tft/set19/compositions.json`（42 套，tft_compositions_v1） |
| DataTFT | `https://api.datatft.com/team/comps` | POST `{"season":"19"}` | `raw/datatft_team_comps.json` |
| DataTFT | `https://api.datatft.com/team/list` | POST `{"season":"19","includeRosterGroups":true}` | `raw/datatft_team_list.json` |
| DataTFT | `https://api.datatft.com/augment-tier/config?platform=tft&season=19` | GET | `raw/datatft_augment_tier.json`（编码评级） |
| OP.GG | `https://op.gg/zh-cn/tft/meta-trends/comps.md` | GET | `data/tft/set19/compositions_opgg.json`（43 套） |
| OP.GG | `https://op.gg/zh-cn/tft/meta-trends/augments.md` | GET | `raw/opgg_augments.md`（19.2b 当前返回 0 条评级，保留 last-good `augments.json`） |
| 腾讯官网 | `https://game.gtimg.cn/images/lol/act/tftzlkauto/json/lineupJson/s19/6/lineup_detail_total.json` | GET | `data/tft/set19/compositions_official.json`（32 套） |
| MetaTFT | `https://api-hc.metatft.com/tft-comps-api/comp_options?queue=1100` | GET | `data/tft/set19/compositions_metatft.json`（68 套，按 cluster 取最优） |

## 调度与限速

- 定时：`17 2 */3 * *`（UTC，约每 3 天一次）；支持 `workflow_dispatch` 手动触发。
- **限速针对单次任务的爬取速度**：脚本严格串行、任意两次请求之间至少间隔 2.5 秒、单请求超时 45 秒、瞬时错误最多重试 2 次（10s/30s 退避）；403/429 不重试、不绕过。一次完整任务只有 8 个请求。
- 每个响应先做结构/数量校验，校验失败不覆盖上一份好数据；失败源写入 `meta.json`，脚本以非 0 退出让 Actions 标红。
- 只有 `data/` 有变化才提交，避免无意义提交。

## 产物

```
data/tft/set19/
├── latest.json                 # 客户端首选：四源阵容合并 + 海克斯评级 + 元数据（约 440 KB）
├── meta.json                   # generated_at / counts / 每个源的状态、耗时、字节数
├── compositions.json           # DataTFT（tft_compositions_v1）
├── compositions_opgg.json      # OP.GG
├── compositions_official.json  # 腾讯官网
├── compositions_metatft.json   # MetaTFT
├── augments.json               # 海克斯评级（当前为 OP.GG 19.1c last-good 种子，335/357 有评级）
└── raw/                        # 各上游原始响应，供追溯/重新归一化
```

`catalog/` 存放客户端同款英雄/装备/羁绊目录，用于把上游 ID/中文名映射成客户端 schema。

## 客户端拉取（后续接入）

- 首选 `https://cdn.jsdelivr.net/gh/baolibaobao/BaiZhu-data@main/data/tft/set19/latest.json`，raw 备用；
- 启动异步拉 `meta.json`，本地缓存 `%LOCALAPPDATA%\BaiZhu\data-cache\`，校验后原子替换，失败回退上次缓存/内置 JSON；
- 详见客户端任务表 T28。

## 说明

- DataTFT 没有公开的开发者文档；上述接口是官网前端实际使用的 `api.datatft.com` 接口（`/team/rank`、`/team/comps`、`/team/list` 需要 POST JSON，`/augment-tier/config` 为 GET），属于公开可访问但非承诺稳定的接口，可能变更或限流。
- 海克斯评级：OP.GG 19.2b markdown 目前返回全 0；DataTFT `augment-tier/config` 返回 19.1 的编码评级串（需按官网前端算法解码）。当前 CI 抓取原始响应，归一化评级表暂用 last-good 种子，解码合并为后续任务。
