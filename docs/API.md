# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 看片单动作

| 动作 | 说明 | 可重放 |
| --- | --- | --- |
| `create-screening-list` | 按一次授权片名检索建单，候选固定至多十版，记录相关性与授权版本 | 是 |
| `submit-screening-tickets` | 提交 1–200 张两版选择票，最大基数匹配后返回新排成与未排成清单 | 是 |
| `claim-screening-copy` | 领队领走分配版，返回版本与放映次序中的下一版；重试不重复发片 | 是 |
| `read-screening-list` | 回读候选、票状态、放映次序和未排成票及原因 | 否 |

`revoke-permission` 在同一写事务内联动看片单：未领走的候选版停用，等待该版的票记为
`skipped`；已领走的版保留原位。领片与撤回并发时由 `BEGIN IMMEDIATE` 串行化，先提交者
生效。可重放动作接受 `Idempotency-Key`，同键不同负载返回 409。
