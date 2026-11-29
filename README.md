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

## 接入服务（scim 包）

`scim/` 是实际给台账系统开通、缩减和收回账号权限的本地 SCIM 接入服务，只依赖标准库。

| 模块 | 职责 |
| --- | --- |
| `scim/crypto.py` | 可信公钥装载与 Ed25519 验签；来源名以签名核验为准，不以正文自述为准 |
| `scim/identity.py` | 按 `person_links` 建立 连接/externalId → 自然人 图谱，输出同名/同编号核对视图 |
| `scim/roster.py` | 单个工厂连接的分页清册、即时停用与雇佣事实（在岗/离岗/厂区） |
| `scim/center.py` | 质量中心按自然人的逐线资质快照与即时撤权 |
| `scim/ledger.py` | 台账端口：内存实现、HTTP 客户端与逐线 PatchOp 构造 |
| `scim/service.py` | 门面：期望权限计算、逐线对账、在途跟踪、签放行闸门、历史签批 |
| `scim/server.py` | 本机 HTTP 接口与按连接独立认证的 Bearer 令牌 |
| `scim/app.py` | 命令行入口 |

### 关键不变量

* **连接内编号**：externalId 和组编号只在本连接内有意义；跨连接认人只看 `person_links` 的独立凭据，没有凭据的引用进入身份待核对清单。
* **权属分离**：工厂只确认在岗、离岗和厂区，临时班组不是签放行资格；中心撤一条线的资质不改变任何雇佣关系，工厂离岗也不清除该员工在别处仍有效的资格。
* **分页与即时停用**：页未送齐时缺席不认定离岗；完整清册的缺席才置为离岗。更高 `issued_revision` 的即时停用不会被同一轮迟到旧页复活。
* **一个账号、逐线生效**：同一自然人在台账只有一份账号号码，各生产线权限分别下发、分别确认；某条线收权不影响其他有效线，更不会注销整个账号。
* **受理不等于实施**：台账 202 只代表收到，服务通过读取逐线实效版本确认；停用尚未落到台账时该线失败关闭、不得新签放行，其他有效线保持可用。
* **历史不追溯**：签放行按当时的在岗关系和生产线权限判定；真实签成的记录始终显示原经办人账号。

### 启动

```sh
python3 source_material.py /tmp/quality-desk-sources
cat > /tmp/tokens.json <<'EOF'
{
  "tok-a":     {"scope": "roster", "connection": "directory-a"},
  "tok-b":     {"scope": "roster", "connection": "directory-b"},
  "tok-center":{"scope": "center", "connection": "quality-center"},
  "tok-admin": {"scope": "admin"}
}
EOF
python3 -m scim.app --export-dir /tmp/quality-desk-sources --tokens /tmp/tokens.json
# 对接录制台账对端时再加 --ledger-url http://127.0.0.1:8765
```

### HTTP 接口（均需 Bearer 令牌，仅监听 127.0.0.1）

| 方法与路径 | 权限 | 说明 |
| --- | --- | --- |
| `POST /sources/ingest` | 来源连接或管理员 | 投递签名信封，验签后路由到名册/中心/身份/台账档案 |
| `GET /rosters/{connection}` | 该连接自己的工厂令牌 | 生产经理看名册同步是否完成、各员工当前状态 |
| `GET /lines/{person}/{line}` | 管理员 | 经办人看这条线当前能否查、能否签及在途原因 |
| `POST /admin/reconcile` | 管理员 | 按人或全量把期望权限逐线与台账对账 |
| `GET /admin/pending` | 管理员 | 身份待核对与台账待落实的工作清单 |
| `GET /admin/identities` | 管理员 | 同名/同编号分组及共同归属证据 |
| `POST /releases/attempt/{entry}` | 管理员 | 记录一次签批尝试及闸门决策 |
| `GET /releases/{entry}` | 管理员 | 已落账签批，含原经办人 |

工厂令牌只能访问本连接名册，跨连接查询返回 403；中心令牌只能投递中心来源；验签失败返回 422。

### 与录制对端联调

```sh
python3 counterpart.py stale --port 8765      # 一个终端：202 受理但实效仍旧
python3 -m scim.app --export-dir /tmp/quality-desk-sources \
    --tokens /tmp/tokens.json --ledger-url http://127.0.0.1:8765
```

`tests/test_server.py` 用 `stale` 与 `confirmed` 两个时点驱动真实 HTTP 台账客户端，验证“受理后阻断新签 → 实施确认后收敛”的完整过程。

