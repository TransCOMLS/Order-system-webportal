# Starting the system, and the accounts in it

Two ways to start. Pick the empty one to test properly; pick the demo when you
want something already full of plausible mess to look at.

## Empty — one administrator, nothing else

```bash
python3 order_portal.py --empty
```

Wipes the database and leaves a single account:

| Sign in as | Password |
|---|---|
| `admin@portal.local` | `admin123` |

Set your own instead with `PORTAL_ADMIN_EMAIL` and `PORTAL_ADMIN_PASSWORD`:

```bash
PORTAL_ADMIN_PASSWORD='something of your own' python3 order_portal.py --empty
```

Nothing else exists — no competitions, no federations, no orders, no other
people. Two things do come with the system rather than with the demo, because
they are reference data rather than anybody's records: the **price list** (16
services) and the **visa routes** (35 countries). Both are editable.

### The order things have to happen in

A competition will not let you invite teams until it is ready, and it tells you
what it is still missing on its own Overview. From empty:

1. **Competitions → New competition.** Tick which sports it runs — that decides
   which tabs the meet shows you.
2. **Overview → upload the regulation.** The document everything else follows.
3. **Programme → start from a template**, or build the events by hand. A
   template lays down age groups, squad limits and the whole event table at once.
4. **Prices → add at least one**, taken from the regulation. These are this
   meet's prices and do not touch the standing price list.
5. Now **Invitations → Issue code**. One code per federation; send it to them.
6. The federation **creates its own account** and redeems the code at
   `/join.html`, which opens their registration: people, entries, rooming,
   accreditation photos, passports, and their invoice.

Steps 2, 3 and 4 are the gate. Try step 5 first if you want to see it refuse —
it names what is missing rather than just saying no.

I walked this whole path on an empty database before writing it down, so it is
the real sequence rather than what the code looks like it should be.

## Demo — a worked championship

```bash
python3 order_portal.py --reset --demo-meet
```

About five seconds. One championship with four federations part-way through
registering, and the awkward cases deliberately in it: a passport expiring too
soon, a nationality with no visa route on file, dietary text nobody can parse, a
flight landing too late for dinner.

These are **demo passwords in a demo database** — they are literals in
`seed_demo_data()` and are not secrets.

### Staff and administration

| Sign in as | Password | Role | What they see |
|---|---|---|---|
| `admin@portal.local` | `admin123` | **admin** | Everything staff see, plus Accounts and the front page at `/site.html` |
| `ploy@portal.local` | `staff123` | **staff** | The queue, competitions, invoices, finance, vendors, the price list. Skills: group bookings, accommodation |
| `beam@portal.local` | `staff123` | **staff** | The same. Skills: has vehicle, venue coordination |

Those are all the staff categories there are: **admin** and **staff**.

### Federations (NF) — password `password123`

| Sign in as | Federation | Team | State |
|---|---|---|---|
| `manager.sgp@demo.example` | Singapore Aquatics | #1 | **submitted** — a finished registration |
| `manager.mas@demo.example` | Malaysia Aquatics | #2 | registering — start here, it is editable |
| `manager.jpn@demo.example` | Japan Swimming Federation | #3 | registering |
| `manager.bhu@demo.example` | Bhutan Swimming Federation | #4 | registering — the awkward one |

### Customers — password `password123`

| Sign in as | Role | What it is |
|---|---|---|
| `somchai@example.com` | **individual** | A person ordering for themselves |
| `alex@globex.example` | **business_admin** | Globex Trading Co., billed monthly on invoice |
| `jordan@globex.example` | **business_user** | Same company, ordinary member of staff |

Use Alex and Jordan together to check what one member of an organisation may see
of another's.

## Either way

- **The public pages need no account**: `/` is the front page, `/live.html?id=N`
  a championship's own page, `/scoreboard.html` the results.
- **The language switch is in the top bar of every page** — English · ไทย — and
  the choice is remembered against the account, not the browser.
- **Change the administrator's password** under Account before anybody else can
  reach this.
