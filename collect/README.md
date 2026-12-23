# PromptDrop 可选收款插件

适用于商户后台。Python 管理订单和发货任务，Node.js 调用 Stapleport Collect SDK 建单并通过 RPC 核对付款。每个订单有独立地址，不接收买家提供的交易哈希。无需提供私钥。SDK 使用托管订单 API 和所选网络的 RPC。

默认在 SP 测试网使用 USDSP。可选 BSC 的 USDT，与 TRON 上的 USDT 不互通。没有接入 BTC、ETH 或人民币汇率服务。插件独立运行，现有页面、人工收款和 NOWPayments 流程保持原样。

## 离线测试

在仓库根目录执行，需要 Python 3.10+ 和 Node.js 22+。安装依赖需要联网。

```sh
cd collect
npm ci --ignore-scripts
python3 -m unittest -v
```

测试模拟建单和到账，并用真实 SDK 在本地拒绝无效参数。测试不发起转账。

## 测试网试用

在 collect 目录下，把 COLLECT_TREASURY 设为自己控制的公开 EVM 收款地址，数据库放到网站和仓库之外的私有持久目录。

```sh
export COLLECT_NETWORK=sp-testnet
export COLLECT_DB="$HOME/promptdrop-test.sqlite"
python3 invoices.py create demo-001 --sku PD-001 --amount 1.25
python3 invoices.py check demo-001
python3 invoices.py claim demo-001
```

这里 1.25 是测试币数量。按输出的 chainId、symbol、address、amount 和 expiresAt（毫秒）显示支付信息。仅在 78756 网络测试。首次查款可能为 pending，模拟环境之外需要实际测试币付款并等待确认。测试成功返回 test_paid，领取始终返回 null。

## 商户对接

- 仅从受信任的后台调用。先将唯一订单号与用户、SKU、报价绑定。金额用十进制字符串，按付款资产计价。买家不能决定金额、数据库路径或订单归属。不要把 CLI 直接暴露为公开接口。
- 建单超时后沿用原订单号、SKU 和报价。若服务端已建单而无法恢复原结果，先人工查账，不要另开订单让用户重复支付。
- 真实环境需单独设置 COLLECT_NETWORK=bsc 和独立数据库。先核实 56 链、收款地址、USDT 合约 0x55d398326f99059fF775485246999027B3197955、费用及归集条件。付款方需要 BNB 支付 Gas。到账与商户实际归集净额分开核对。
- 升级前暂停领取，备份原数据库。执行 `npm ci --ignore-scripts`，所有发货进程统一使用新版和同一份原数据库。首次使用时自动增加 deliveries 表。重新打开收银台时，用原参数调用 create 重新核账。只有成功返回支付信息才可展示付款地址。出现异常时隐藏旧地址和二维码，暂停发货。买家已转账时只查款，切勿提示再次付款。
- 按订单号调用 check。pending 可稍后重查。任一来源发现到账，即使只付了一部分、另一来源报错或稍后读数归零，confirming 都会阻止重新展示原金额。继续 check，只有到期前两路核验均足额且累计增量精确匹配时，BSC 订单才会进入 ready。expired、review 需人工核账。
- 在共享同一数据库的发货进程中调用 claim。仅首次成功领取返回 order 和 sku，可用于现有 ship.py 的同名参数。买家和人民币成交价从商户订单读取。null 不能发货。领取不代表交付完成。
- 本插件不会运行 ship.py 或发送下载链接。上线前请单独处理下载服务、用户鉴权、发货日志和令牌的私有存储。

## 确认交付和处理发货中断

正式订单领取后进入 `claimed`。可用以下命令查询尚未确认交付的订单和单笔进度。示例中的订单号、商品编号和回执号需换成商户自己的记录。

```sh
python3 invoices.py unconfirmed
python3 invoices.py delivery order-001
```

先核实商品已发给正确买家。仅生成下载链接或写入 ship.py 的发货日志，无法证明链接已成功发出。确认发送成功后，用商户系统的唯一交付回执号登记结果。

```sh
python3 invoices.py confirm order-001 --sku PD-001 --receipt shipment-001
```

插件核对订单号、商品编号、收款配置和领取状态，保存回执号的 SHA-256 摘要和时间，状态变为 `delivered`。时间以 Unix 秒表示。回执号限 4 到 128 个英文字母、数字、下划线或连字符。切勿将下载令牌、客户信息或链接用作回执号。同一订单用原回执重试只返回原记录，其他订单不能复用回执号。该命令仅登记经商户核实的交付结果。

进程中断后先查 `unconfirmed`。升级前已领取的订单也会列出，未知领取时间显示为 null。查商户发货记录和发送结果，已交付的只补确认。确认没有发出时再由运营人员核对原订单并处理。结果不明时暂停并人工核查，避免重复生成下载链接或重新收款。

安装或测试付款遇到问题？在 [Discord 客服频道](https://discord.gg/R2mCNM9GgT) 使用 `/ask` 提问。请勿公开密钥、付款链接或客户信息。
