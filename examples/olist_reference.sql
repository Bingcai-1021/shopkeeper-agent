-- MySQL 8. Reference queries for the official Olist snapshot.
-- 2018 H1, delivered orders in São Paulo state. BRL excluding freight.
SELECT COALESCE(p.category_en, p.product_category_name, 'unknown') AS category,
       SUM(i.price) AS merchandise_amount_brl
FROM orders AS o
JOIN customers AS c ON c.customer_id = o.customer_id
JOIN order_items AS i ON i.order_id = o.order_id
JOIN products AS p ON p.product_id = i.product_id
WHERE o.order_status = 'delivered'
  AND c.customer_state = 'SP'
  AND o.order_purchase_timestamp >= '2018-01-01'
  AND o.order_purchase_timestamp < '2018-07-01'
GROUP BY category
ORDER BY merchandise_amount_brl DESC, category
LIMIT 5;

-- 2018 H1, delivered orders with comparable actual and estimated dates.
SELECT c.customer_state,
       COUNT(*) AS comparable_orders,
       SUM(DATE(o.order_delivered_customer_date) > DATE(o.order_estimated_delivery_date)) AS late_orders,
       ROUND(100.0 * AVG(DATE(o.order_delivered_customer_date) > DATE(o.order_estimated_delivery_date)), 2)
           AS late_percent
FROM orders AS o
JOIN customers AS c ON c.customer_id = o.customer_id
WHERE o.order_status = 'delivered'
  AND o.order_delivered_customer_date IS NOT NULL
  AND o.order_estimated_delivery_date IS NOT NULL
  AND o.order_purchase_timestamp >= '2018-01-01'
  AND o.order_purchase_timestamp < '2018-07-01'
GROUP BY c.customer_state
HAVING COUNT(*) >= 100
ORDER BY late_percent DESC, c.customer_state;

-- First delivered order in 2017. A later delivered purchase within 90 days counts once.
WITH delivered_orders AS (
    SELECT c.customer_unique_id, o.order_purchase_timestamp AS purchased_at
    FROM orders AS o
    JOIN customers AS c ON c.customer_id = o.customer_id
    WHERE o.order_status = 'delivered'
),
first_purchases AS (
    SELECT customer_unique_id, MIN(purchased_at) AS first_at
    FROM delivered_orders
    GROUP BY customer_unique_id
)
SELECT COUNT(*) AS cohort_buyers,
       SUM(EXISTS (
           SELECT 1
           FROM delivered_orders AS next_order
           WHERE next_order.customer_unique_id = f.customer_unique_id
             AND next_order.purchased_at > f.first_at
             AND next_order.purchased_at <= f.first_at + INTERVAL 90 DAY
       )) AS repeat_buyers_90d
FROM first_purchases AS f
WHERE f.first_at >= '2017-01-01' AND f.first_at < '2018-01-01';

-- Independent reconciliation for every order where both source joins would fan out.
WITH item_totals AS (
    SELECT order_id, SUM(price) AS merchandise_amount, SUM(freight_value) AS freight_amount
    FROM order_items GROUP BY order_id HAVING COUNT(*) > 1
),
payment_totals AS (
    SELECT order_id, SUM(payment_value) AS paid_amount
    FROM order_payments GROUP BY order_id HAVING COUNT(*) > 1
)
SELECT COUNT(*) AS orders_checked,
       SUM(f.order_id IS NULL OR f.merchandise_amount <> i.merchandise_amount
           OR f.freight_amount <> i.freight_amount OR f.paid_amount <> p.paid_amount) AS mismatches
FROM item_totals AS i
JOIN payment_totals AS p ON p.order_id = i.order_id
LEFT JOIN order_financials AS f ON f.order_id = i.order_id;
