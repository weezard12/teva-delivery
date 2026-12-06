# Open questions

What still needs an answer from the business or from the providers, and what the service does
until then. Each one is a setting, so the answer needs no code change.

## Which status sends the order to Cargo

Answered on 2026-12-01: in Konimbo a person presses שידור on each order. The office's training
video (stage 1, 2026-12-06) shows the same: no status sends an order, the office presses שידור
on each order before printing, after rewriting the address in the form Cargo reads. With the
`konimbo` source leave `konimbo_status_transmit` empty; the service then reads the number that
שידור wrote. Whether the office keeps pressing שידור or the service creates the shipments
itself (the `cargo` source, which needs the customer codes) is the business's choice, asked on
2026-12-06. What follows is for a store whose integration sends on a status change.

Konimbo's Cargo integration sends an order when its status changes, but which status triggers
it is set in Konimbo. The service needs its exact name (`konimbo_status_transmit`) and when to
set it (`transmit_on`):

- If it is a status of its own ("נשלח ל-Cargo" or similar), set it on `claim` so the label is
  ready when packing ends, or on `complete`.
- If it is awaiting pickup (`ממתין לאיסוף`) itself, the shipment exists only after completion,
  so the label is printed after the order is marked; set the transmit status to the same name.
- Until it is set, nothing is sent to Cargo by the service, and a shipment number can be
  linked by hand.

## Where a packed self-pickup order goes

The training video (stage 2, 2026-12-06) moves the packed orders of a batch to awaiting pickup
(`ממתין לאיסוף`) and does not show self pickup. Konimbo's admin menu has a separate list,
"ממתין לאיסוף עצמי", so a packed self-pickup order gets `status_awaiting_self_pickup`
(default `ממתין לאיסוף עצמי`) and waits for the customer apart from the boxes waiting for
Cargo. Asked on 2026-12-06 whether that list is a status of its own. If it is only a view of
awaiting pickup, leave the setting empty: every packed order then gets awaiting pickup.

## Closing orders and the customer's emails

In the training video (stage 3, 2026-12-06) the office closes orders once the courier took
them: it ticks the awaiting pickup list and moves it with Konimbo's bulk update to `סגורה`,
choosing an email template ("נשלח ללקוח - שליח", "נשלח ללקוח - נקודות איסוף") so the customer
is told the package is on its way. The bulk update's first choice is `הזמנה חדשה`, and the
trainer warns that a slip there returns every shipped order to the lists; the import flags
such an order (`store_packed_before`). The service does not close orders: it cannot tell when
the courier took a box (Cargo's status call needs the customer code), and Konimbo's documented
API has no call that sends an email template. For the same reason the service's
`ממתין לאיסוף עצמי` sends no email of its own; whether the office sends the template of that
name by hand is asked on 2026-12-06.

## An order sent to Cargo that goes to awaiting inventory

In the training video (stage 2) the order that went to awaiting inventory had already been
sent to Cargo (שידור comes before packing), and the office did not touch its shipment. The
service does the same: the shipment stays, and its label is printed when the order is packed
later. Asked on 2026-12-06 whether the office cancels such a shipment in Cargo.

## Where Konimbo shows the Cargo shipment number

Seen in the training video (2026-12-06): after שידור the order's last history line shows
`CARGO SHIPMENT ID :<8 digits>`, and the order list's shipping column says "מעקב משלוח". The
default `shipment_number_pattern` reads that line in either order of its parts (the screen is
right to left), and settings saved with the old default take the new one. Still to confirm on
one real order read with the API: the line's exact text, and whether the API also returns a
tracking field. Until a number is found a person links it from Cargo by hand.

## Pickup points

Cargo's BOX service (pickup points) needs the pickup point the customer chose, and Konimbo's
order API has no field for it. The training video (2026-12-06) shows where Konimbo keeps it: in
the address, "<point name>, <street> <number>, <city> <point number>" (numbers such as 10548 and
10751). The address check flags a pickup point order whose address names no point
(`pickup_point_missing`), which the office hands to customer service. With the default `konimbo` source Konimbo's
integration sends it. With the `cargo` source the service never asks Cargo for a pickup point
shipment (`pickup_point_unknown`): the office sends those orders from Konimbo (שידור), and the
service reads the number back from the order or a person links it. To end that, one real
pickup point order read with the API would show whether Konimbo keeps the chosen point, and it
would have to map to the Cargo point ID that `shipments/create` takes (`box_point_id`).

## Keys and access

- Konimbo API token (`TEVA_KONIMBO_TOKEN`).
- Cargo API token (`TEVA_CARGO_TOKEN`): enough for labels. The customer codes
  (`_CUSTOMER_CODE_EXPRESS`, `_BOX`) only if the service should create shipments, or check
  numbers with Cargo and follow delivery.
- The workspace sign-in key (`TEVA_AUTH_DELIVERY_KEY` in teva-media-master, the same value as
  `TEVA_AUTH_SERVICE_KEY`).
- Optional: an Anthropic API key for the AI fallback.

## To confirm with the warehouse

- The exact names of the statuses (learned from the store on the settings screen).
- The label printer's ID in teva-printer.
- The payment statuses that allow packing, if payment should be checked.
- Whether a skipped order should go back to the queue automatically or only by hand (today:
  by hand, from the queue screen).
