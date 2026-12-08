# HTTP 字段

启动前设置 CATALOG_VIEWER_TOKEN、CATALOG_EDITOR_TOKEN 和 CATALOG_PUBLISHER_TOKEN，三个值须各不相同且至少 24 字符。
通过 Authorization: Bearer … 传递凭据。服务监听回环地址时，可直接从同机调用。各角色可用 CATALOG_<ROLE>_ACTOR 绑定稳定业务账号。

| 方法 | 路径 | 输入或作用 |
|---|---|---|
| GET | /healthz | 运行时版本、SQLite 日志模式和当前发布 |
| GET | /v1/profile | 项目场景、查询样例和操作名称 |
| POST | /v1/search | query 对象和可选 observe 布尔值，记录曝光后返回 impression_id |
| POST | /v1/feedback | impression_id、item_id、event |
| GET | /v1/deltas | after、ceiling、limit，游标页只含变更元数据 |
| GET | /v1/releases | 版本、策略摘要和草稿状态 |
| POST | /v1/preview | revision、可选 examples 数组 |
| POST | /v1/ingest | 一个或多个具备 id 和单调 sequence 的 events |
| POST | /v1/stage | policy 对象 |
| POST | /v1/publish | revision、expected_generation、可选校验字段 |
| POST | /v1/rollback | expected_generation、target_generation |
| POST | /v1/operate | command、payload、expected_generation |
| GET | /v1/audit | after |
| GET | /v1/measurements | generation |
| POST | /v1/reviews/preview | 复盘参数对象，只试算不落库 |
| POST | /v1/reviews/publish | 复盘参数对象，需 Idempotency-Key，原子切换现行复核单 |
| GET | /v1/reviews/live | 当前发布的复核单完整清单 |
| GET | /v1/reviews/sheet | review_no，读取指定历史复核单 |
| GET | /v1/reviews | limit，复核单发布历史 |

变更请求需指定 Idempotency-Key。同账号使用相同键重放内容会读回原结果。换内容须换键。
输入错误、未授权、版本冲突分别返回 400、401/403、409。错误响应带 error 和 message。

复盘接口仅 publisher 可用。参数：front_slots（前位位次上限，默认 1）、min_exposures（每段最小曝光样本，默认 5）、arrival_threshold（到达率合格线，默认 0.7）、lift_threshold（选中率提升判定倍数，默认 1.25）、可选 generation（限定发布窗口）。
每段给出前/后位两个桶的曝光、选中、完成回执及选中率、到达率，verdict 取值：intrinsic（两桶到达均达标，路线本身顺手）、position_driven（仅靠前位信号且选中率显著提升）、weak（两桶到达均不达标）、pending（单一位次、样本不足或到达反馈冲突，留待人工复核）。结论只跟随实际到达与反馈，不随位次翻转。
发布采用新版本追加与单行现行指针原子切换：事务失败时旧版完整清单保持可读。回执主键去重与幂等键共同保证补录、重试不会重复计入已确认的曝光。
