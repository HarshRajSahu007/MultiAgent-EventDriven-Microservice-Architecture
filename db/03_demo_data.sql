-- Demo data, for development and tests only. Never load this in production.
-- Each new person gets a few orders of their own when they first ask (DEMO_ORDERS=on in
-- orders-tools). This one belongs to somebody else, so that tests can show that nobody,
-- not even a fooled agent, can read or refund another person's order.
INSERT INTO orders.orders (id, user_id, item, total_cents, status, card_last4, ordered_at, delivered_at)
VALUES (9001, '00000000-0000-4000-8000-000000000001', 'Espresso machine', 64900, 'delivered', '7777',
        now() - interval '6 days', now() - interval '2 days');
