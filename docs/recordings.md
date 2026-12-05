# Packing clips and package photos

Two optional parts of packing, asked for by Refael on 2026-12-05 and approved on the condition
that they stay optional: the packing screen can film each order while it is packed, and the
packer can photograph the open box before "סיום הזמנה", a photo that can be emailed to the
customer. An admin finds an order's clips and photo beside its products on the review screen,
"תיעוד אריזה", when a customer says something was missing.

Everything here is off until an admin turns it on.

## The switches

On the warehouse settings screen (`PATCH /api/v1/settings`, `services/warehouse_config.py`).
Safe mode and normal mode share them, as they share every warehouse setting; the mock store
keeps its own.

| Setting | Default | What it does |
| --- | --- | --- |
| `recording` ("הקלטת אריזה") | off | The packing screen films each visit to an order |
| `package_photo` ("צילום החבילה") | off | The photo step before "סיום הזמנה" |
| `package_photo_required` ("חובה לצלם") | off | "סיום הזמנה" waits for a confirmed photo or "ללא תמונה" with a reason. Does nothing while the photo is off |
| `photo_email` ("שליחת תמונה ללקוח") | off | The confirmed photo is emailed to the customer. Needs the photo on |
| `photo_email_subject`, `photo_email_body` | Hebrew text | `{שם}` and `{מספר הזמנה}` are filled in per order |
| `recording_days` | 60 | Clips older than this are deleted |
| `photo_days` | 365 | Photos older than this are deleted |
| `media_cap_gb` | 0 (no cap) | Past it, the oldest clips are deleted first, across all modes |

Without storage (`TEVA_STORAGE_URL`, below) in live mode, recording and photos stay off whatever
the switches say, and `GET /api/v1/info` (`media`) tells the screen why. Demo mode keeps the
files in `<data_dir>/media` when no bucket is set.

## Recording

A clip is one visit of the packing screen to one order: it starts when the order opens and
ends when the screen leaves it (next, previous, skip, pause, the overview), when the page
closes, or after 15 minutes without a packing action. A package of several orders lists its
clip under each of them (`recording_orders`).

1. The screen picks a clip ID (a UUID) and starts it: `PUT /api/v1/media/recordings/{id}`
   with the package, the recorder's type (`video/webm;codecs=vp8`, `video/mp4`) and the
   station's name. The answer names the mode (`store`), and every piece goes to that mode even
   if an admin switches the screens meanwhile.
2. The browser's recorder cuts the video into 5-second pieces. Each is kept in the browser
   (IndexedDB) until the service has it: `PUT …/recordings/{id}/pieces/{seq}?store=`, at most
   8 MB. Sending a piece twice is harmless; another piece under the same number is refused.
3. `POST …/recordings/{id}/finish?store=` says how many pieces there were and why it ended.
4. The media worker (`services/media_worker.py`, a thread of its own, every 20 seconds) joins
   the pieces with ffmpeg without re-encoding (`-c copy`), so a player can seek, saves a poster
   frame and deletes the pieces. A clip with pieces missing is kept as `partial`; one whose
   screen sent nothing for 30 minutes is closed with what arrived. Without ffmpeg the pieces are
   kept as they came (they play; seeking is poor).

Only the packer who holds the order can start a clip or send its pieces. Recording never blocks
packing: a missing camera, a refused permission or a failed upload is shown on the screen and
packing goes on.

Clip states: `recording`, `uploaded` (finished, waiting for the join), `ready`, `partial`,
`empty`, `deleted` (the row stays, the files are gone).

## The package photo

With `package_photo` on, the packing screen offers "צלם את החבילה" once every product and note
is marked, by button or by voice ("צלם", "תצלם את החבילה"). The photo is a draft until the
packer confirms it ("אשר תמונה"); taking another replaces the draft.

- `POST /api/v1/media/fulfillments/{id}/photo` uploads a draft JPEG (at most 6 MB), only by the
  packer who holds the package.
- The actions `take_package_photo`, `confirm_package_photo` and `skip_package_photo` (with a
  reason, up to 300 characters) go through `Work.act` like every other action, so buttons and
  voice behave the same.
- With `package_photo_required` on, "סיום הזמנה" is refused (`photo_required`) until the photo
  is confirmed or skipped with a reason.
- Reopening a packed package sets its photos aside (`superseded_at`): the box changed, so the
  next completion needs a new photo.

## The customer email

When an order is finished ("סיום הזמנה") with a confirmed photo and `photo_email` on, one
outbox job (`customer.email`, key `email:photo:<order id>`) is queued per order of the package,
so an order gets at most one email, ever. The email carries the photo inside it (no link to the
server) with the products and quantities. The customer's address comes from the Konimbo order.

| Where | What happens |
| --- | --- |
| Mock store, safe mode | Recorded as `dry_run` and never sent; the screen shows "would be sent to c•••@gmail.com" |
| Normal mode with Konimbo writes off | The same |
| A trial of normal mode | Sent only for the trial's orders |
| Normal mode | Sent once |

The job never waits for the order's Konimbo writes and never holds them up. It runs only once
the package is packed; a package reopened meanwhile is waited for, up to seven days. An order
with no valid address is cancelled as `customer_no_email`. The job marks itself as sent before
it hands the message to the mail server: a send whose answer was lost is `uncertain` and is
never repeated without a person, like a Cargo shipment. A refused send is retried with a growing
pause (up to six attempts), then shown as failed.

**The mail provider** is one small port (`domain/ports.py`, `Mailer`) with two versions in
`providers/mail.py`: `none` (the default: each email is kept on its order as not sent) and
`smtp` (any provider that offers SMTP). Another provider's API is one new class there and one
line in `providers/factory.py`.

## The review screen

`GET /api/v1/media/packages` (admins) searches packages that have clips or photos by Konimbo
order number, customer name, packer and dates. Safe mode and normal mode are searched together,
each result marked with its mode; the mock store only on its own, because its order numbers can
repeat real ones. `GET …/packages/{id}?store=` gives one package: its orders and products
(ordered, packed, missing), its notes, the timeline of packing actions with their times, its
clips, photos and emails. The clip plays from `GET …/recordings/{id}/video?store=`, which serves
ranges (`Range: bytes=…`, answered `206`), so the player can seek to the moment a product was
marked. `GET …/usage` says how much each mode stores.

A photo is shown to admins, to the packer who took it and to the packer holding its package.
Clips are for admins only.

## Storage

One S3 bucket, `teva-packing`, that only the service reaches; the browser never talks to it.
Keys hold the mode, a date and a random ID, never a customer:
`normal/recordings/2026/12/05/<clip id>.webm`, `normal/pieces/<clip id>/000001`,
`normal/photos/2026/12/<photo id>.jpg`. The rows are in each mode's own database
(`recordings`, `recording_pieces`, `recording_orders`, `package_photos`).

**Garage.** The server had no S3 storage, and MinIO's free edition was archived in 2026, so
production runs [Garage](https://garagehq.deuxfleurs.fr/) next to the service
(`deploy/compose.storage.yml`, the image in `deploy/storage/`): one node, no replication, on a
Docker network only the service shares, its files in the `storage-meta` and `storage-data`
volumes. Garage creates the bucket and the service's key from the deploy's values on its first
start (`--single-node --default-bucket`), and a restart changes nothing. Any other S3 server
works through the same settings (path-style requests).

**Size.** About 450 MB per recorded hour (1280×720, 15 frames a second, about 1 Mbit/s): at 4
recorded hours a day, about 110 GB for 60 days. A photo is about 0.3 MB. The disk cap keeps it
in bounds. There is no backup of the server yet; losing its disk loses the clips.

**Retention** (the media worker): clips after `recording_days` (the mock store's after 7 days),
photos after `photo_days`, unconfirmed drafts after a day, a replaced draft at once, and the
oldest finished clips first when `media_cap_gb` is passed.

## Setting it up

On the Docker server, after the service with this feature is deployed:

```bash
bash deploy/setup-recordings.sh             # Garage next to the service
bash deploy/setup-recordings.sh --existing  # or an S3 server that already runs
bash deploy/setup-recordings.sh --check     # check the storage the service has
bash deploy/setup-mail.sh                   # the SMTP details and a test email
bash deploy/setup-mail.sh --test you@example.com
```

`setup-recordings.sh` looks for S3 servers already running, shows the free disk, makes the key,
stores `RUNTIME_ENV`, deploys, and then writes, reads back and deletes a test file from inside
the service (`python -m teva_delivery.media_check storage`). `setup-mail.sh` sends a test email
from inside the service before it stores anything. Neither turns a switch on.

Then, on the settings screen: turn recording and the photo on in the mock store, pack an order,
and watch its clip on "תיעוד אריזה"; then in safe mode. The email last: during a trial of
normal mode, on one order.

## Privacy

Video only, no sound. Logs hold clip, photo, job and order IDs, sizes, counts and codes: never
video, names, email addresses, the email's text or the mail server's answer. An email address
is shown masked. The packing screen shows "● מקליט" whenever it records; telling the employees
that the table is filmed, and why, is the business's step.
