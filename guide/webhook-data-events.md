# CreatorHub 绑定账号作品同步 Webhook 接入文档

本接口由 CreatorHub 向下游推送绑定账号的作品快照。一个 HTTP 请求包含一条作品事件。接入方提供 CreatorHub 实例可访问的回调地址，例如 `https://receiver.example.com/webhooks/creatorhub`，双方为每个来源实例配置共享密钥。下文路径为建议，实际地址由下游提供。

## 订阅绑定账号作品

打开「通知渠道 → Webhook 事件中心」，填写 HTTP 回调地址和密钥，新建时默认「订阅全部事件」，包含绑定账号作品同步。关闭后清空勾选，可点击预设「仅绑定账号作品」。也可以通过订阅 API 提交 `event_types: ["data.account_work.upserted"]`。全选保存为 `["*", "data.account_work.upserted"]`。数据事件需要按完整事件名订阅，已有的 `*` 和其他通配符订阅继续接收原有业务事件。

启用订阅后，手动同步、作品健康巡检、账号范围增长监控写入作品时，新增作品或对外字段变化会产生事件。重复同步相同数据、仅刷新采集时间、仅修改原始 JSON 中未导出的字段，都不会产生事件。启用订阅本身不会回填历史作品。

## HTTP 接口与验签

CreatorHub 使用 `POST` 发送请求，正文为 UTF-8 JSON。回调地址应直接响应，发送端不会跟随 HTTP 重定向。默认请求超时为 10 秒，可在订阅内调整。

| 请求头 | 含义 |
|---|---|
| `Content-Type` | `application/json; charset=utf-8` |
| `X-CreatorHub-Event` | 事件类型，与正文的 `type` 对应 |
| `X-CreatorHub-Delivery` | 发送端的数字事件 ID，普通事件与正文的 `id` 对应，可用于排查投递日志 |
| `X-CreatorHub-Timestamp` | 本次请求发送时间，Unix 秒。重试时重新生成，签名只覆盖请求正文 |
| `X-CreatorHub-Signature-256` | `sha256=` 加 HMAC-SHA256 的小写十六进制结果 |

先读取未经解析的完整请求体字节，以共享密钥的 UTF-8 字节为密钥计算 HMAC-SHA256，并使用恒定时间比较函数校验签名。验签通过后再解析 JSON 并根据正文的 `type` 路由。保留原始字节，包括中文字符、空格和换行，重新序列化会改变签名结果。消息重放通过持久化事件 ID 去重。

```python
import hashlib
import hmac


def verify_signature(raw_body: bytes, signature: str, secret: str) -> bool:
    if not secret or not signature.isascii():
        return False
    expected = "sha256=" + hmac.new(
        secret.encode("utf-8"), raw_body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature)
```

| 接收结果 | 建议 HTTP 响应 |
|---|---|
| 已持久化、已持久化的重复事件、已处理的过期快照 | `204 No Content` |
| 已验签的 `webhook.test` 连通性测试 | `204 No Content`，无需写入作品 |
| 缺少签名或验签失败 | `401 Unauthorized` |
| JSON 或事件字段无效、版本暂不支持 | `400 Bad Request` |
| 数据库或持久化队列暂不可用 | `503 Service Unavailable` |

CreatorHub 将任意 HTTP `2xx` 视为投递成功。其他状态、连接错误和超时均视为失败，`4xx` 也会计入重试。响应体无需提供业务状态码。

## 消息格式

现有 Webhook 外层沿用 `id`、`type`、`aggregate_type`、`aggregate_id`、`created_at` 和 `data`。后续数据事件可沿用 `data` 的元数据字段，并为各自的 `record` 定义字段及版本。

```json
{
  "id": 1042,
  "type": "data.account_work.upserted",
  "aggregate_type": "account_work",
  "aggregate_id": "shipinhao:17:987654",
  "created_at": "2026-12-17T04:00:01Z",
  "data": {
    "schema_version": 1,
    "event_id": "79013019-891b-4cd6-a38e-604213d46632",
    "data_type": "account_work",
    "operation": "upsert",
    "change": "updated",
    "observed_at": "2026-12-17T04:00:00+00:00",
    "record": {
      "platform": "WECHAT_CHANNELS",
      "account_id": 17,
      "item_id": "987654",
      "desc": "作品文案",
      "media_type": "video",
      "publish_time": 1797476400,
      "status": "",
      "play_count": 12500,
      "like_count": 480,
      "comment_count": 32,
      "collect_count": 0,
      "share_count": 20,
      "cover_url": "https://cdn.example.com/cover.jpg",
      "video_url": null,
      "duration": 12500,
      "share_url": "https://weixin.qq.com/sph/example",
      "author": {
        "account_id": 17,
        "platform": "WECHAT_CHANNELS",
        "platform_user_id": "creator-123",
        "handle": null,
        "nickname": "创作者",
        "avatar_url": "https://cdn.example.com/avatar.jpg"
      }
    }
  }
}
```

| 字段 | 含义 |
|---|---|
| `id`、`created_at` | 实例内整数事件 ID，以及事件入队时间（ISO 8601 UTC） |
| `type` | 订阅使用的事件名。此事件固定为 `data.account_work.upserted` |
| `aggregate_type` | 固定为 `account_work` |
| `aggregate_id` | 当前实例内的作品标识，格式为 `内部平台编码:本地账号ID:平台作品ID`。微信视频号使用与 `record.item_id` 一致的作品标识，优先取 `objectNonce`。来源有多个实例时，接收端需为每个实例提供独立的命名空间 |
| `data.schema_version` | 对应数据类型的消息格式版本，首版为整数 `1` |
| `data.event_id` | 每条数据事件的 UUID，同一条事件的重试沿用该 ID，接收端可用它去重 |
| `data.data_type`、`data.operation` | 此事件固定为 `account_work` 和 `upsert` |
| `data.change` | `created` 表示本地首次建档，`updated` 表示已存在的作品发生变化。接收端都按作品标识做 upsert |
| `data.observed_at` | 本次采集时间，ISO 8601 UTC。重试及并行采集可能导致消息乱序，接收端可用它判断数据新旧 |
| `data.record` | 作品当次对外字段快照。互动数沿用 `accountwork` 已保存的值。旧记录或缺失指标可能沿用数据库默认的 0 |
| `record.platform` | 对外平台编码。抖音 `DOUYIN`、快手 `KUAISHOU`、小红书 `XIAOHONGSHU`、微信视频号 `WECHAT_CHANNELS`。其他平台沿用原编码 |
| `record.account_id`、`item_id` | 本地绑定账号 ID（整数）和平台作品 ID（字符串）。微信视频号优先使用原始数据的 `objectNonce`，缺失或为空时回退到本地保存的作品 ID。请勿用该字段重新拼接 `aggregate_id`。保留作品 ID 字符串类型，避免长数字转型时丢失精度 |
| `record.desc`、`media_type`、`status` | 作品文案、媒体类型（如 `video`、`images`）和平台状态，均为字符串。文案与状态可为空字符串，状态取值随平台变化 |
| `record.publish_time` | 平台发布时间，Unix 秒，未取到时为 `null` |
| `record.play_count`、`like_count`、`comment_count`、`collect_count`、`share_count` | 播放、点赞、评论、收藏、分享计数，均为整数快照。缺失指标可能为 `0`，计数可能下降，接收时按快照覆盖 |
| `record.cover_url` | 已保存的 HTTP(S) 封面图片地址，缺失时为 `null` |
| `record.duration` | 视频时长。微信视频号的 `videoPlayLen` 从秒转换为整数毫秒（例如 12.5 秒推送 12500），`durationMs` 直接透传。其他来源保留原始值和类型（数字或字符串）。图文或缺少时长时为 `null`。即使没有视频直链也可能有时长 |
| `record.video_url` | 从已保存的作品快照提取的 HTTP(S) 视频直链。图文、无直链、需解密或音视频分轨时为 `null`。平台直链可能过期，或需要平台的请求头和登录态 |
| `record.share_url` | 抖音视频使用 `https://www.douyin.com/video/{item_id}`，图文使用 `https://www.douyin.com/note/{item_id}`，均不携带原始分享参数。快手视频和图文使用 `https://www.kuaishou.com/short-video/{item_id}`。小红书图文和视频使用 `https://www.xiaohongshu.com/explore/{item_id}`，有 `xsec_token` 时附加该参数和可用的原始 `xsec_source`。微信视频号使用已保存且已校验的分享链接，其他情况为 `null` |
| `record.author` | 对应绑定账号的资料快照。账号资料不存在时为 `null`，单独修改账号资料不会触发作品事件 |
| `record.author.account_id`、`platform` | 当前实例的本地账号 ID 和平台，与作品外层字段一致 |
| `record.author.platform_user_id` | 已保存的平台用户标识，优先使用平台账号的 `sec_uid`，其次使用 `uid` |
| `record.author.handle`、`nickname`、`avatar_url` | 已保存的平台账号名、昵称和 HTTP(S) 头像地址，缺失字段为 `null` |

正常情况下，作品与事件在同一 SQLite 事务中保存。事件写入在独立的事务保存点内执行，事件写入失败时会记录错误并继续保存作品，本批未成功入队的事件不会自动补发。事件正文只包含上面列出的作品字段。接收端用原始请求体校验 `X-CreatorHub-Signature-256`，成功持久化后返回 HTTP `2xx`。数据事件和业务通知分别扫描及投递，并分别保留近期已完成记录。后台会重试失败事件，自动投递最多尝试 5 次。多订阅方部分成功时，已经成功的接收方也可能收到重试，按 `data.event_id` 去重即可。

`cover_url`、`video_url`、`duration` 和 `author` 是版本 1 的新增可空字段。升级前已经入队的消息可能没有这些字段，接收端应兼容字段缺失。

四个平台的出口编码同时用于 `record.platform` 和 `record.author.platform`。已经入队的历史消息保留入队时的编码。

## 下游落库与幂等

1. 通过回调路径或该路由对应的密钥配置识别来源实例。消息体没有实例 ID。多个 CreatorHub 实例可使用不同的回调路径，分别配置密钥。
2. 按 `type` 分发事件。此事件按 `data.schema_version = 1` 解析，允许新增字段和历史消息缺少可选字段。
3. 在同一个数据库事务里，用 `(来源实例, data.event_id)` 唯一索引登记收件，再用 `(来源实例, aggregate_id)` 定位作品。已登记的事件直接确认。升级前已入队的视频号事件可能仍使用 `objectId`。若下游已按旧键保存作品，请先建立新旧键映射，避免重复建档。
4. 对作品做原子 upsert。先将 `data.observed_at` 解析成 UTC 时间，旧于已保存快照时仅登记收件。相同采集时间可用同一来源的外层 `id` 作为接收端的比较规则。计数使用快照值覆盖，无需累加。
5. 提交成功后返回 `204`。需要异步处理时，可以先把完整事件写入持久化收件表或消息队列再确认，由消费者执行同样的幂等和顺序判断。

在「通知渠道 → 推送记录」选择「Webhook 投递明细」，可按订阅和结果筛选最近 300 条请求。在「Webhook 事件中心 → 详情」可查看同一事件各次投递的订阅名称、接收主机、时间、耗时、状态码及响应摘要。明细随事件清理，升级前的记录不回填，连通性测试不计入事件明细。

此事件仅覆盖新增和更新。作品下架、删除或历史全量导入需要另行约定。后台每轮投递结束后等待约 15 秒再扫描，实际到达时间取决于积压和回调耗时。达到 5 次自动尝试后，可在 Webhook 事件中心对保留的事件手动重试。

## 联调验收

1. 下游提供回调 URL，双方配置同一个非空密钥。保存并启用订阅后，在 CreatorHub 点击测试投递，确认下游收到已验签的 `webhook.test` 并返回 `204`。
2. 在 CreatorHub 手动同步一个有新作品或作品字段确有变化的绑定账号。确认事件中心出现 `data.account_work.upserted`，下游按 `aggregate_id` 写入作品。测试投递只验证连通性与签名。
3. 在联调环境重放同一条事件，确认下游仍返回 `204`，作品和后续处理没有重复。先接收较新快照再发送旧快照，确认旧数据不会覆盖新数据。
4. 在联调环境验证错误签名返回 `401`，临时存储故障返回 `503`。恢复后检查 CreatorHub 的自动重试或手动重试能完成落库。
