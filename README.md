# 流转 · 投递中心

接收投递请求，分配可过期的执行租约并核对完成回执。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 报文版本清单导入

报文样式除逐行登记外，还可成组导入。每次 `POST /api/payload/imports` 就是一张「样式导入登记单」：

```sh
curl -X POST http://127.0.0.1:8000/api/payload/imports -H 'Content-Type: application/json' -d '{
  "端点编号": "E16", "清单编号": "E16-V2", "启用版本": "v2",
  "样式": [
    {"报文类型": "M1", "内容版本": "v1", "字节上限": 1024},
    {"报文类型": "M2", "内容版本": "v1", "字节上限": 512}
  ]
}'
curl http://127.0.0.1:8000/api/payload/imports/1          # 回看登记单（含失败行原始内容）
curl http://127.0.0.1:8000/api/payload/imports?端点编号=E16  # 也接受 endpoint / status 过滤
```

- 每行保留原内容版本、实际字节上限和原始内容；负数、零或非数字的字节上限计为失败行，失败行原样留存供补正。
- 只有整份清单全部通过才发布。报文样式与端点启用在同一事务内写入，发布失败不会留下半套样式。
- 同清单编号再次提交视为补正：内容相同则返回原处理结果（`重复上传: true`），内容不同则登记为新修订号并关联原登记单。
- 登记单状态为 `已受理` / `部分失败` / `校验失败`；失败登记单可凭编号随时回看。

入队时 `POST /api/dispatch/jobs` 可带 `endpoint` 与 `message_type`。服务端读取最近一张已受理登记单作为「受理依据」，冻结在任务上并校验字节上限；超限返回 413。`GET /api/dispatch/jobs/{id}` 或 `/receipt` 可凭原入队编号回看受理依据，即使后续清单已更正，该编号对应的版本也不会改变。

