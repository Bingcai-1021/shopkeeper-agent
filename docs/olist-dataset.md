# Olist 数仓启动与对账

默认数据集为 [Olist 官方巴西电商快照](https://www.kaggle.com/olistbr/brazilian-ecommerce/home/)。原数据按 CC BY-NC-SA 4.0 发布。下载 ZIP 到 `data/olist/olist.zip`，该目录由 Git 忽略。快照的订单时间为 2016-09-04 至 2018-10-17，币种是巴西雷亚尔 BRL。

## 准备 MySQL 和数据

1. 在本地 `.env` 配置 MySQL 应用账号 `baicai1021` 的密码，变量名为 `SHOPKEEPER_MYSQL_PASSWORD`。从仓库根目录启动基础设施。

   ```powershell
   docker compose --env-file .env -f docker/docker-compose.yaml up -d
   ```

   本机如果已有 Olist MySQL 在 `3307` 运行，可以启动其余服务，继续使用该数仓。

   ```powershell
   docker compose --env-file .env -f docker/docker-compose.yaml up -d elasticsearch kibana qdrant embedding
   ```

2. 首次初始化的容器会创建应用账号并自动执行 [olist.sql](../docker/mysql/olist.sql)。复用旧卷时，先用管理员账号创建或更新 `baicai1021` 的密码，再运行该 SQL 授权。Compose 的环境变量只会在首次初始化时配置数据库账号。
3. 从 ZIP 导入快照，按提示输入 MySQL 管理员密码。也可在运行脚本的进程中通过 `OLIST_MYSQL_PASSWORD` 传入密码。导入固定写入 `dw_olist`，重复执行会事务性更新七张表。

   ```powershell
   uv run python -m app.scripts.import_olist data/olist/olist.zip
   ```

   已导入订单的数仓可用管理员账号单独补充评价表。重复执行只插入尚无评分记录的订单。

   ```powershell
   uv run python -m app.scripts.import_olist data/olist/olist.zip --reviews-only
   ```

4. 按主 README 配置模型和 Embedding 服务，然后构建知识库并启动后端。

   ```powershell
   uv run python -m app.scripts.build_meta_knowledge
   uv run fastapi dev main.py
   ```

前端按主 README 启动。Olist 使用 `meta_olist`、两套带 `olist_` 前缀的 Qdrant 集合及 `olist_value_index`，应用账号对 `dw_olist` 拥有 SELECT 和 SHOW VIEW 权限，以读取业务数据并通过 EXPLAIN 预检视图查询。已有数据库若出现 MySQL 1345 错误，请使用管理员账号执行 `GRANT SHOW VIEW ON dw_olist.* TO 'baicai1021'@'%';`，然后重新查询。

## 表粒度

| 表 | 一行的数据 | 行数 |
| --- | --- | ---: |
| `orders` | 订单头 | 99,441 |
| `order_items` | 订单中的一件商品 | 112,650 |
| `order_payments` | 订单中的一条支付记录 | 103,886 |
| `order_reviews` | 一笔已评分订单的最新有效评分 | 98,673 |
| `customers` | 订单对应的买家位置记录 | 99,441 |
| `products` | 商品，含原始品类及英文映射 | 32,951 |
| `sellers` | 卖家 | 3,095 |

`order_financials` 按订单分别预聚合商品金额、运费及支付金额。按品类或卖家统计商品金额时，从商品明细取值。按支付方式统计实付金额时，从支付明细取值。复购按 `customer_unique_id` 识别买家。

评价从 `olist_order_reviews_dataset.csv` 导入。仅采用 1 至 5 的整数评分，同一订单按答复时间、创建时间、评价 ID 和评分依次取最大值。平均评分按已评分订单计算。一笔订单在其包含的每个品类内各计一次。平均配送时长使用已送达订单从下单到实际送达的秒数除以 86,400，两个时间须齐全且送达时间不早于下单。

## 验证查询

在 `dw_olist` 执行 [参考 SQL](../examples/olist_reference.sql)，依次核对圣保罗州品类销售额、各州送达超期率、2017 年首购队列的 90 天复购人数，以及同一订单含多件商品和多笔支付时的金额。金额结果使用 BRL。指标定义与字段别名见 [Olist 元数据配置](../conf/olist_meta_config.yaml)。

| 查询 | 官方快照参考结果 |
| --- | --- |
| 2018 年上半年圣保罗州已送达商品销售额第一的品类 | `health_beauty`，212,633.79 BRL |
| 2018 年上半年圣保罗州送达超期率 | 782 / 17,453，4.48% |
| 2017 年首购且成功送达队列的 90 天复购 | 42,131 位首购买家，896 位复购 |
| 同时有多件商品及多笔支付的订单对账 | 275 单，0 单金额不符 |
