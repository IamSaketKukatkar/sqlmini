-- A tiny made-up shop, to try sqlmini with:  sqlmini run examples/demo.sql
CREATE TABLE customers (id INTEGER, name TEXT, city TEXT);
CREATE TABLE orders (id INTEGER, customer_id INTEGER, amount REAL, status TEXT);
CREATE INDEX orders_customer ON orders (customer_id);

INSERT INTO customers VALUES
  (1, 'Asha', 'Pune'), (2, 'Bilal', 'Delhi'), (3, 'Chen', 'Pune'), (4, 'Divya', NULL);
INSERT INTO orders VALUES
  (100, 1, 250.0, 'paid'), (101, 1, 40.5, 'paid'), (102, 2, 99.0, 'refunded'),
  (103, 3, NULL, 'pending'), (104, 3, 10.0, 'paid'), (105, 9, 75.0, 'paid');

-- Every customer with what they have paid; customers with no paid orders still appear.
SELECT c.name, COUNT(o.id) AS paid_orders, SUM(o.amount) AS total
FROM customers c LEFT JOIN orders o ON o.customer_id = c.id AND o.status = 'paid'
GROUP BY c.name
ORDER BY total DESC, c.name;

-- NULL is "unknown": this finds neither the NULL city nor, with NOT, its opposite.
SELECT name FROM customers WHERE city = 'Pune';
SELECT name FROM customers WHERE NOT (city = 'Pune');
SELECT name FROM customers WHERE city IS NULL;

-- The plan the optimizer chose for a join with a filter.
EXPLAIN SELECT c.name, o.amount FROM orders o JOIN customers c ON o.customer_id = c.id
WHERE o.customer_id IN (1, 3) AND o.amount > 20;
