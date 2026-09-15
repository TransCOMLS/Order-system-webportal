# Demo accounts

Every account `--demo-meet` creates, and what each is for. These are **demo
passwords in a demo database** — they are literals in `seed_demo_data()` and are
not secrets. Change them before anything real runs on this.

## Build a clean demo

```bash
python3 order_portal.py --reset --demo-meet
```

`--reset` wipes the database and reseeds it; `--demo-meet` builds one worked
championship on top. Takes about five seconds. Then open
<http://127.0.0.1:5000> — the front page needs no sign-in.

## Staff and administration

| Sign in as | Password | Role | What they can do |
|---|---|---|---|
| `admin@portal.local` | `admin123` | **admin** | Everything staff can, plus user accounts and the front page at `/site.html` |
| `ploy@portal.local` | `staff123` | **staff** | The queue, competitions, invoices, finance, vendors, the price list. Skills: en-th and th-en translation |
| `beam@portal.local` | `staff123` | **staff** | The same. Skills: has vehicle, venue coordination — so the two are told apart when work is assigned |

Those are all the staff categories there are: **admin** and **staff**. Only an
admin sees Accounts and Front page.

## Federations (NF)

Each federation is its own account and holds its own team. Password for all
four: `password123`.

| Sign in as | Federation | NOC | Team | State |
|---|---|---|---|---|
| `manager.sgp@demo.example` | Singapore Aquatics | SGP | #1 | **submitted** — a finished registration to read |
| `manager.mas@demo.example` | Malaysia Aquatics | MAS | #2 | registering — still editable |
| `manager.jpn@demo.example` | Japan Swimming Federation | JPN | #3 | registering |
| `manager.bhu@demo.example` | Bhutan Swimming Federation | BHU | #4 | registering — the awkward one, with a nationality that has no visa route on file |

Sign in and go to **Competitions**, or straight to `/team.html?id=<number>`.
Start with MAS if you want something you can change; SGP is the one to look at
if you want to see a completed registration.

## Customers (the translation and camp side)

| Sign in as | Password | Role | What it is |
|---|---|---|---|
| `somchai@example.com` | `password123` | **individual** | A person ordering for themselves |
| `alex@globex.example` | `password123` | **business_admin** | Globex Trading Co. — billed monthly on invoice, can see everything their organisation ordered |
| `jordan@globex.example` | `password123` | **business_user** | The same company, ordinary member of staff — sees their own orders, not the company's whole account |

Alex and Jordan are the pair to use for checking what one member of an
organisation may see of another's.

## Worth knowing before you start

- **The public pages need no account at all**: `/` is the front page,
  `/live.html?id=1` the championship's own page, `/scoreboard.html` the results.
- **The demo championship is competition 1.** Its public page is already up.
- **Federations 2, 3 and 4 are mid-registration on purpose**, with the awkward
  cases in them: a passport expiring too soon, a nationality with no visa route,
  dietary text nobody can parse, a flight landing too late for dinner.
- **The language switch is in the top bar of every page** — English · ไทย — and
  the choice is remembered against the account, not the browser.
