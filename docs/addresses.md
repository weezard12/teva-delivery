# The shipping address check

Customers sometimes leave an address that no courier can deliver to: "null", "אין", a street
without a house number, a post office box, a city that does not exist. The service checks
every home delivery's address when the order is imported, shows what it found on the queue
and the packing screen, and lets a person decide. It never holds an order by itself.

## What is checked

Konimbo keeps the address as one line ("שם הרחוב 3, שם העיר", as its documentation shows).
`domain/address_check.py` reads the city, the street and the house number out of it, whatever
the order of the parts, with or without commas, a floor, an apartment, a zip code or
"ישראל" at the end, and compares them with Israel's official lists (below).

| Finding | Level | When |
| --- | --- | --- |
| `address_missing` | problem | the address is empty |
| `address_placeholder` | problem | placeholder words only: "null", "none", "test", "אין", "לא ידוע", "שם הרחוב 3, שם העיר", marks or numbers |
| `address_po_box` | problem | a post office box ("ת.ד.", "תא דואר"); a courier does not deliver to one |
| `city_missing` | problem | no city can be found |
| `city_unknown` | problem | the city is on none of the lists, even with a typo or two |
| `street_missing` | problem | no street, in a locality that has streets |
| `house_number_missing` | problem | no house number, in a locality that has streets |
| `street_unknown` | notice | the street is not on the city's list (spelling worth a look) |
| `address_in_english` | notice | written in English: the city is checked, the street cannot be |
| `phone_missing` | notice | no phone; the courier needs one |
| `phone_invalid` | notice | no Israeli number among the ones given (05X, 07X, landlines, +972) |

A kibbutz, moshav or village (a locality of a regional council), or a locality the street list
names no streets in, needs no street or house number: the locality's name, often with the
family's, is the address there. City names are matched by every name the lists give them
(official, other spellings, English) plus common short forms (ת"א, פ"ת, ב"ש, ראשל"צ), with
quotes, hyphens, final letters and double letters (קרית / קריית) ignored and a small number of
typos allowed in long names. Street names are matched the same way, with and without "רחוב",
"שדרות", "דרך" and the like.

Pickup point (BOX) and self-pickup orders have no home address and are not checked
(`skipped`).

## The official lists

The Central Bureau of Statistics publishes two lists on data.gov.il, the government's open
data portal:

- the localities, resource `5c78e9fa-c2e2-4771-93ff-7f400a12f7ba` (code, Hebrew and English
  name, regional council; about 1,300 rows);
- the streets with their other spellings, resource `bf185c7f-1a4e-4662-88c5-fa118a244bda`
  (locality, street code, name, and whether the name is official or "synonym of" an official
  one; about 150,000 rows; street 9000 is the locality itself, and its synonyms are other
  spellings of the locality's name).

They are read through CKAN's documented API (`https://data.gov.il/api/3/action/`):
`resource_show` says when a resource last changed, and `datastore_search`
(`records_format=csv`, `limit=32000`, `sort=_id`) returns its rows a page at a time. Nothing
about any order is sent: the lists come to the service, and the check runs here, so no
customer's address leaves the server. The lists are public and need no key.

`providers/places.py` (`OfficialPlaces`) keeps them:

- The service ships with the localities (`providers/lists/localities.json`), so the city is
  checked from the first minute, offline, in every mode.
- In live mode the worker asks every ten minutes whether the lists are due
  (`TEVA_ADDRESS_LISTS_DAYS`, 7 by default; 0 turns the reading off). When they are, a thread
  of its own asks data.gov.il whether either list changed, and downloads both only when one did
  (eight requests, a few seconds). A list that comes back much shorter than expected is not
  used. The result is kept in `<TEVA_DATA_DIR>/places/official-lists.json.gz`, so a restart
  uses it at once.
- A read that fails keeps the lists in use and is tried again at the next interval. The log
  says it failed, with the exception's type only.
- When a new edition is in use, every open order is checked again, and the screens are told.

All three modes share one copy. To refresh the shipped localities (after a new locality is
founded), run `python -m teva_delivery.providers.places src/teva_delivery/providers/lists/localities.json`
and commit the file.

## Where the result is kept

Each order keeps its check (`orders.address_level`, `orders.address_check`: the findings, the
city, street and number read, whether the street was compared with the lists, and the edition
of the lists) with what it was made from: the address, the phone, the shipping kind, the
lists' edition and the version of the rules (`CHECK_VERSION` in `services/addresses.py`). The
import checks a new order, and checks again only when one of those changed.

## What a person decides

The queue shows a package whose address has a finding, with the address and what was found;
"כתובות לבדיקה" lists only the packages a person should look at (`GET /api/v1/queue?address=attention`).
The packing screen shows it on the order. Anyone signed in can decide, per order
(`POST /api/v1/fulfillments/{id}/address` with `order_id`, `decision` and an optional note):

- `approved`, "the address is right": for that version of the address. If the customer's
  address or phone changes in Konimbo, the approval no longer applies, the new address is
  checked on its own and the screen says the approval was for the old one.
- `contact_customer`, "contact the customer first": the package waits. It is not opened for
  packing, not offered by "next order", not completed, and no shipment or label is made for
  it (`address_contact_customer`) until someone marks the address right or takes the mark off.
  A package being packed keeps its packer, who pauses it. If the address changes in Konimbo
  meanwhile, the screen says so, and the mark stays until someone looks.
- `clear`: takes the mark off.

A decision writes nothing to Konimbo or Cargo. The audit (`order.address_decided`) records who
decided what, for which order, and the level of the check, never the address or the note.

## Privacy

The address appears in an API answer only for an order with a finding or a decision, and in
no log. The note a person writes is kept with the decision and shown on the screen only.
