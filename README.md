# 跨厂 SCIM 同步与逐线签批权限

值班目录和质量中心最外层采用 SCIM ListResponse、PatchOp 等消息格式。

`sync_id` 与 `as_of` 是目录同步请求上下文，包含起点和读视图编号。分页字段沿用 SCIM 的 1 基索引。`issued_revision` 是该连接自己的权威时序。

外部账号是连接和 `externalId` 的组合，`person_links` 是独立身份关联方的记录，每一项明确连接及不可复用的人员标识。工厂负责雇用、班组和厂区，中心负责工序的具体能力。`account` 表示台账统一账号，`line` 表示台账对该生产线单独落权限。

台账的录制往返包括发送更新、读取生产线实效版本和已完成签批记录。

## 来源资料

资料中的人物、站点和业务记录均为合成。各来源目录的 `public.pem` 由演练工具生成，可以当作本次联调通过独立渠道取得的来源公钥。同一来源的记录使用这一把公钥。跨次导出会重新生成密钥。导出目录应放在工作目录之外。

每份记录的 `body_b64` 解码后是原始 UTF-8 JSON 字节，包含 `source`、`id` 和该记录的 `data`。在这段字节上验证以 Base64 保存的 Ed25519 签名 `signature_b64`。原文中的来源名只是待核对信息，受信公钥需从预先认可的来源取得。记录内容用于解释演练中的台账、回执和变更。

## 本地对端

端口仅监听本机。启动第一份通信记录可以用以下命令。其他时点用 `python3 counterpart.py --help` 查看。

```sh
python3 counterpart.py stale --port 8765
```

对端只从 `data/counterparts.json` 读取录制的请求和回复，每个时点独立启动。HTTP 返回的 `source` 与 `id` 对应来源档案。成功受理的 HTTP 状态和后续业务回执并非同一份事实。

## 使用环境

使用 Python 3.11.2 标准库和 OpenSSL 3.0，无需安装第三方 Python 包。

```sh
python3 source_material.py /tmp/split-directory-quality-desk-sources
python3 -m unittest discover -s tests -v
```

这里的测试运行资料导出、独立验签和本项目可用的本地对端。
