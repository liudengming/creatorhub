# Webhook 数据事件

## 订阅绑定账号作品

打开「通知渠道 → Webhook 事件中心」，填写 HTTP 回调地址和密钥，关闭「订阅全部业务事件」，点击预设「仅绑定账号作品」。也可以通过订阅 API 提交 `event_types: ["data.account_work.upserted"]`。数据事件需要按完整事件名订阅，已有的 `*` 和其他通配符订阅继续接收原有业务事件。

启用订阅后，手动同步、作品健康巡检、账号范围增长监控写入作品时，新增作品或对外字段变化会产生事件。重复同步相同数据、仅刷新采集时间、仅修改原始 JSON 中未导出的字段，都不会产生事件。启用订阅本身不会回填历史作品。

## 消息格式

现有 Webhook 外层沿用 `id`、`type`、`aggregate_type`、`aggregate_id`、`created_at` 和 `data`。后续数据事件可沿用 `data` 的元数据字段，并为各自的 `record` 定义字段及版本。

```json
{
  "id": 1042,
  "type": "data.account_work.upserted",
  "aggregate_type": "account_work",
  "aggregate_id": "shipinhao:17:123456",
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
      "item_id": "123456",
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
| `type` | 订阅使用的事件名。此事件固定为 `data.account_work.upserted` |
| `aggregate_id` | 当前实例内的作品标识，格式为 `内部平台编码:本地账号ID:平台作品ID`。来源有多个实例时，接收端需为每个实例提供独立的命名空间 |
| `data.schema_version` | 对应数据类型的消息格式版本，首版为整数 `1` |
| `data.event_id` | 每条数据事件的 UUID，同一条事件的重试沿用该 ID，接收端可用它去重 |
| `data.data_type`、`data.operation` | 此事件固定为 `account_work` 和 `upsert` |
| `data.change` | `created` 表示本地首次建档，`updated` 表示已存在的作品发生变化。接收端都按作品标识做 upsert |
| `data.observed_at` | 本次采集时间，ISO 8601 UTC。重试及并行采集可能导致消息乱序，接收端可用它判断数据新旧 |
| `data.record` | 作品当次对外字段快照。互动数沿用 `accountwork` 已保存的值。旧记录或缺失指标可能沿用数据库默认的 0 |
| `record.platform` | 对外平台编码。抖音 `DOUYIN`、快手 `KUAISHOU`、小红书 `XIAOHONGSHU`、微信视频号 `WECHAT_CHANNELS`。其他平台沿用原编码 |
| `record.publish_time` | 平台发布时间，Unix 秒，未取到时为 `null` |
| `record.cover_url` | 已保存的 HTTP(S) 封面图片地址，缺失时为 `null` |
| `record.video_url` | 从已保存的作品快照提取的 HTTP(S) 视频直链。图文、无直链、需解密或音视频分轨时为 `null`。平台直链可能过期，或需要平台的请求头和登录态 |
| `record.share_url` | 当前仅输出已保存且已校验的视频号分享链接，其他情况为 `null` |
| `record.author` | 对应绑定账号的资料快照。账号资料不存在时为 `null`，单独修改账号资料不会触发作品事件 |
| `record.author.account_id`、`platform` | 当前实例的本地账号 ID 和平台，与作品外层字段一致 |
| `record.author.platform_user_id` | 已保存的平台用户标识，优先使用平台账号的 `sec_uid`，其次使用 `uid` |
| `record.author.handle`、`nickname`、`avatar_url` | 已保存的平台账号名、昵称和 HTTP(S) 头像地址，缺失字段为 `null` |

正常情况下，作品与事件在同一 SQLite 事务中保存。事件写入在独立的事务保存点内执行，事件写入失败时会记录错误并继续保存作品，本批未成功入队的事件不会自动补发。事件正文只包含上面列出的作品字段。接收端用原始请求体校验 `X-CreatorHub-Signature-256`，成功持久化后返回 HTTP `2xx`。数据事件和业务通知分别扫描及投递，并分别保留近期已完成记录。后台会重试失败事件，自动投递最多尝试 5 次。多订阅方部分成功时，已经成功的接收方也可能收到重试，按 `data.event_id` 去重即可。

`cover_url`、`video_url` 和 `author` 是版本 1 的新增可空字段。升级前已经入队的消息可能没有这些字段，接收端应兼容字段缺失。

四个平台的出口编码同时用于 `record.platform` 和 `record.author.platform`。已经入队的历史消息保留入队时的编码。
