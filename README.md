# Competition, Accommodation, Logistic Management System (CALMS)

A customer + staff web portal for TransCOM Language Service, and the system
that runs their championships. Individual and organisation customers build
orders from the published service price list
(accommodation, meals, transport, training facilities) or raise a
hotel/venue/transport/scheduling request, staff work them through a shared queue,
and money follows either a pay-now or bill-monthly path.

**Stack:** Python + Flask + SQLite, vanilla HTML/CSS/JS frontend, no build step.

[CHANGELOG.md](CHANGELOG.md) traces how this grew from the single file that
was uploaded to what is here now. The same history as a plain text file, for
reading away from a Markdown renderer, is [CHANGELOG.txt](CHANGELOG.txt) —
regenerate it with `python3 changelog_txt.py` after editing the Markdown.

Starting it for the first time, and every account in the demo:
[DEMO-ACCOUNTS.md](DEMO-ACCOUNTS.md). `--empty` leaves one administrator and
nothing else, which is how it will actually arrive somewhere.

## Run it

```bash
pip install -r requirements.txt
python3 order_portal.py              # creates + seeds portal.db, serves http://localhost:5000
python3 order_portal.py --reset      # wipe and reseed the demo data
python3 order_portal.py --selftest   # end-to-end API test suite (1,313 checks)
python3 order_portal.py --demo-meet  # + a worked championship to click through
python3 order_portal.py --i18n-report # how much of the interface is in Thai
python3 order_portal.py --port 8080  # serve somewhere else
```

**What it calls itself** is a setting, not a literal in the source:
`PORTAL_SYSTEM_NAME` is the long form that introduces it (the sign-in page, the
head of a letter, an email subject) and `PORTAL_SYSTEM_SHORT` is what fits in a
top bar and a browser tab a hundred times a day. They default to
*Competition, Accommodation, Logistic Management System* and *CALMS*; in Thai, *ระบบบริหารจัดการการแข่งขัน ที่พักและขนส่ง*. Renaming it again is two
environment variables and a restart, and the Thai rendering lives in the
translation table beside everything else. The company the portal was built
for is a separate setting, `PORTAL_COMPANY_NAME`: the system's name travels,
the company's does not.

Environment overrides: `PORTAL_SECRET_KEY` (set this in production — the
built-in dev key is printed as a warning on start), `PORTAL_DB`,
`PORTAL_TOKEN_TTL`, and the exchange-rate settings below.

### Something to look at

Starting fresh seeds accounts, orders and the price list — and no competition,
so the half of this portal that runs a championship opens empty. `--demo-meet`
fills that in with one meet, end to end:

```bash
python3 order_portal.py --reset --demo-meet
# Demo meet seeded as competition 1: 4 teams, 62 events, 4 vehicle runs,
# 24 passports checked, 424 meal covers, 12 entries against a standard,
# 12 training slots, 30 officials on duty
```

Then open `/competition.html?id=1` as `admin@portal.local`. The awkward cases
are deliberately in it rather than a tidy sample where everything is fine — a
passport that expires too soon to travel, a swimmer on a nationality nobody has
filled in a visa route for, a dietary line the portal cannot read and names
instead, a flight landing at 22:40 that misses dinner, a short-course entry
time that cannot settle a long-course standard either way.

It is seeded through the portal's own API rather than by writing rows, which is
slower and worth it: the demo goes through every validation a team manager's
typing would, so a rule that has quietly broken shows up here rather than in
front of a customer. Nothing forces its way past a gate either — the regulation
is uploaded before any federation is invited, because that is the gate this
portal puts in front of inviting anybody.

### Demo accounts

| Email | Password | Role |
|---|---|---|
| admin@portal.local | admin123 | admin |
| ploy@portal.local | staff123 | staff (bookings) |
| beam@portal.local | staff123 | staff (travel/venue) |
| somchai@example.com | password123 | individual customer |
| alex@globex.example | password123 | business admin (Globex, invoice-billed) |
| jordan@globex.example | password123 | business user (Globex) |

Customers sign themselves up from the login screen, as an **individual** or as
an **organisation** (which creates the organisation and makes them its
administrator). Signup can only ever produce a customer account — staff and
administrator logins exist solely through *Accounts*, which only an
administrator can reach.

### Passwords

Nothing here ever holds somebody's password, so nobody — including the
administrator who created their account — is ever shown one.

- **A new account gets a link, not a password.** It is single-use, expires in
  three days, and lets the person set their own. Where a mail server is
  configured it goes to them and nobody else sees it; where one is not, it
  comes back to the administrator to pass on, which is still a link that works
  once rather than a password read down a phone.
- **"Forgotten your password?"** on the sign-in page sends the same kind of
  link, good for four hours. It answers identically whether or not the address
  has an account here, because which of a list of addresses does is worth
  knowing on its own, and it goes through the same throttle as signing in so
  the form cannot be used to mail-bomb somebody or walk a list.
- **The old password keeps working until the link is used**, so a reset sent by
  mistake locks nobody out. Asking for a second link kills the first.
- **Only the hash of the token is stored.** A copy of the database is not a way
  into anybody's account.
- Using a link signs the person straight in — they have just proved they can
  read the address the account is registered to, which is what the sign-in form
  asks of them — and clears any sign-in throttle against that account.

### What signup asks for

| | Individual | Organisation |
|---|---|---|
| Required | full name, email, password, phone | organisation name, contact person, work email, password, phone, billing address |
| Optional | country, address | tax / company registration ID, country |

An organisation starts on **prepaid** terms; an administrator switches it to
monthly invoicing (and sets the payment terms) once it's approved.

## Thai and English

Most of the people who will run a meet on this read Thai, and the portal was
written in English throughout. There is a switch in the top bar of every page —
**English · ไทย** — and it takes effect immediately.

- **The choice is remembered against the account**, not just the browser, so a
  coordinator who signs in from the pool office on the morning of the meet gets
  Thai without setting it again. It is sent with every API call as well, so a
  refusal comes back in the language the screen is already in.
- **Translation happens on the rendered page.** There are several thousand
  user-visible strings here and most are not in the markup at all — they are
  built in JavaScript as each pane renders. So a dictionary maps the English
  string to its Thai, a walk over the document swaps any text node matching one
  exactly, and an observer re-runs it on whatever the next render puts in. A
  pane written a year ago is translated without being touched.
- **Nobody's data is translated.** A team called "Open water" would be rewritten
  by a dictionary that knows that phrase, so the walk skips any subtree marked
  `data-no-i18n`, and fields that hold data have only their placeholder touched,
  never their value.
- **What has no translation yet stays English** rather than becoming a
  missing-key marker, which is why the portal is usable at any level of
  coverage.
- **Thai typography is not Latin typography.** Thai stacks a vowel above the
  consonant and a tone mark above that, so the page gives it more line height,
  and it has no spaces between words, so the browser is told to break on
  syllables rather than anywhere.

### The house style

A translation reads as machine output when it is assembled a string at a time
by somebody following the English word by word. The rules the table is written
to, set out in full beside it in the source:

- **A button is a verb and nothing else**; a label is a noun. `บันทึก`, never
  `ทำการบันทึก`, never a sentence.
- **No pronouns.** Thai interfaces do not say ฉัน or คุณ about the person using
  them. `ของฉัน` for "my orders" is idiomatic and stays; a คุณ that the English
  never had is the smell of word-by-word translation, and a check refuses it.
- **No ครับ or ค่ะ.** They commit the system to a gender and a familiarity it
  has no business having.
- **Say the noun.** Thai tolerates far less ellipsis than English: `ล้างที่เลือก`
  is a fragment where `ล้างรายการที่เลือก` is a phrase.
- **Use the term the sport already uses.** ฮีท, ไม้ผลัด, ช่องว่าย,
  รอบชิงชนะเลิศ are what is said on a Thai pool deck.
- **Question marks are English punctuation.** A Thai question ends with หรือไม่.
- **The careful ones are the words that decide what somebody does.** วีแกน and
  เจ are not the same diet, and the kitchen cooks what the word says.

### Numbers in the middle of a sentence

A dictionary keyed on whole strings can never match "5 orders", "Lane 3" or
"180 covers across 5 days", because the number is different every time — so a
Thai page kept a scattering of English wherever a count appeared, which is most
places. An entry may therefore be written with `#` standing for a number:

```python
"# orders": "# รายการงาน",
"Men # m Free": "ฟรีสไตล์ # ม. ชาย",
```

The numbers are taken out of the text, the pattern is looked up, and they are
put back in the order they were found. It has a second property worth having:
it only ever fires on wording the portal itself generated, so a committee that
renames an event to something of their own stops matching and their name is
left exactly as they typed it.

### Getting it reviewed by somebody who reads Thai

The translation was written by somebody who reads Thai and is not a native
speaker, and the fix for that is a Thai colleague reading it — which will only
happen if it can be done in a spreadsheet rather than in a Python file:

```bash
python3 order_portal.py --i18n-export thai-review.xlsx   # send this to them
python3 order_portal.py --i18n-import thai-review.xlsx   # read it back
```

Give it a `.xlsx` name and it writes a workbook: Excel opens it with no
encoding to think about, and it carries its own instructions in Thai on a sheet
in front of the words, so the task does not need a covering email. Give it a
`.csv` name and it writes a CSV instead, with a byte-order mark — without one
Excel reads a UTF-8 CSV as Windows-874 and every Thai string arrives as
mojibake, which is exactly the sort of thing that makes somebody give up on the
favour you asked them for.

Either comes back the same way. Reading a workbook means reading what *Excel*
saved rather than what we wrote — a shared-string table, and a cell the reviewer
left alone simply missing rather than empty — so the cell reference decides the
column; counting the cells that happen to be present would shift every later
column one to the left. Import
refuses more readily than it applies: a suggestion for a string that no longer
exists is reported rather than guessed at, a suggestion that would leave one
Thai word standing for two different English ones is refused outright, and the
result has to parse as Python before anything is written. The file as it was is
kept beside it as `.bak`.

### How much is translated, and what is not

```bash
python3 order_portal.py --i18n-report
# Thai coverage of the page chrome: 880 of 907 strings (97%), 1239 in the table.
# Still English, most-used first: …
```

The report reads the strings out of the pages themselves rather than out of a
list somebody maintains, so it cannot drift from what is on screen. It covers
the short pieces of chrome a dictionary can hold — headings, buttons, table
headers, labels, placeholders. **Long prose is excluded on purpose**: a
paragraph explaining a rule is a translation job for a person, not a dictionary
lookup, and those paragraphs are still in English.

Growing the coverage is a one-line change per string: run the report, take the
strings from the top of the list, and add them to `TRANSLATIONS`.

**The translations were written by somebody who reads Thai but is not a native
speaker.** Before this goes in front of customers a Thai colleague should read
the table through — `--i18n-export` above is there to make that a spreadsheet
and a coffee rather than a job in a Python file.

What the report counts is the chrome in the page markup. It cannot see strings
that only exist in JavaScript or in the label tables on the Python side, and
those were where the English was hiding: the report read 66% while a third of
every Thai screen was still English, because most of this interface is built at
render time rather than written into the HTML. The way that was found was to
load every pane in Thai in a real browser and list the text nodes that still
had Latin letters in them. That is worth doing again after any large pane is
added; the report on its own will not tell you.

### PDFs stay in English

The PDF writer here uses the built-in Helvetica family, which is WinAnsi-encoded
and has no Thai glyphs at all. Embedding a Thai font would mean shipping a font
file and writing a TrueType subsetter — real work, and not one to do by halves.

So a PDF is a Latin document for now. What the code will *not* do is fail
silently: Thai run through the Latin-1 encoder comes out as a line of question
marks that reads as a broken printer rather than a missing font, so it is
marked `[Thai omitted]` instead. Nobody signs a letter with a hole in it by
accident.

CSV and Excel are UTF-8 and carry Thai perfectly well, and most of what goes to
an outside reader — an invitation letter to an embassy, a rooming list to a
hotel — is wanted in English anyway.

## The public face

Most people who ever reach this system will never have an account. They are
somebody's parent looking for a start time, a federation press officer after the
medal tally, a sponsor checking their logo is up. So the front door is a public
landing page, not a sign-in form — sign in is a link on it.

```
/                 every championship whose page is up, and what is racing today
/live.html?id=N   one championship's own page
/scoreboard.html  the full results board, as before
```

**A page is built out of blocks, and the committee arranges them.** There are
eleven kinds — a hero banner, words, a photograph, a gallery, a video, the medal
tally, the latest results, what is on, news, a countdown and a row of sponsor
logos. Each is added, given a heading, filled in, hidden, deleted, and moved up
or down from **Competition → Public page**. The order is stored as a number per
block and saved as one whole list, so a block moved three places is one write
rather than three that could half-apply.

The meet carries its own tagline, banner photograph and accent colour, so two
championships do not look like the same website with the names changed.

**Turning the page on is separate from publishing results.** A committee wants
the page up months early with a photograph and a countdown while the racing has
not happened, so `public_page` and `results_published` are two switches. A medal
tally or a results block on a page whose results are not published says so
rather than showing an empty table. The timetable and the start lists, though,
go public with the page — those are what a family reads the week before, when no
result exists yet.

### The front page is the administrator's

A meet's page is arranged by the staff running that meet. The **landing page**
is not any meet's — it is the front door of the company, it outlives every
championship on it, and the person who should be changing it is not the person
running a session on a Tuesday. So it has a page of its own at `/site.html`,
open to administrators only, and it is a separate thing from
**Competition → Public page**.

It takes most of the same blocks — a hero banner, words, a photograph, a
gallery, a video, sponsors — plus two that only mean something on a front page:
**Championships**, the grid of meets whose own pages are up, and **Taking part**,
the panel that sends federations and customers to sign in. It does not take a
medal tally or a timetable, because those belong to a meet.

Until an administrator adds a block, the page shows the arrangement it shipped
with: the championships, then the panel. Adding one block makes the page theirs
from then on. The banner's headline, the line under it and the accent colour are
set on the same screen; leave the headline blank and it uses the name of the
system, leave the tagline blank and it says what is racing today.

### What is safe about it

This is the part of the system a stranger can reach without any credential at
all, so the rules are narrow and each lives in one place:

- **A picture is public because somebody put it on a page, and for no other
  reason.** `/public/media/<id>` serves an attachment only if a *visible* block,
  a gallery entry, a published news item or the meet's own hero points at it,
  and that meet's page is up. Hiding the block takes the picture away with it.
  Everything else in the attachment store — passports, boarding passes,
  regulations — answers 404, not 403: whether it exists is not a stranger's
  business either. One honest caveat: a public picture is served with a
  day's cache lifetime, so hiding a block stops it being *served* at once but a
  browser that already fetched it may keep showing its copy until that expires.
  Treat the public page as publication, which is what it is.
- **A video is rebuilt, not passed through.** Only YouTube and Vimeo links are
  accepted; the id is pulled out of whatever was pasted and a fresh
  `youtube-nocookie.com/embed/<id>` built from it, so nothing riding on the end
  of the link comes along. Any other host is refused rather than framed.
- **Everything typed into a block is escaped** before it reaches a reader, and
  blank lines become paragraphs, so a volunteer writing a notice at 23:00 gets
  the gaps they expect and cannot accidentally run anything in somebody's
  browser.
- **An announcement is written and published separately**, and an unpublished
  one is nowhere near the public page.
- **The live blocks fetch the same public endpoints the scoreboard uses.** There
  is one definition of what a result may say about a person, not a second copy
  that drifts.

### Thai on the public pages

The public pages go through the same `render_page()` as everything else, so the
English · ไทย switch works on them too — and two rules meet here that are worth
saying out loud.

**The prose on these pages is translated, even though prose elsewhere is not.**
The rule everywhere else is that a paragraph explaining a rule is a translation
job for a person, not a dictionary lookup. These few sentences are the
exception: they are the front door, the people reading them are the least likely
of anyone here to read English, and there are only four of them.

**A committee's own words are never translated.** A block headed "Opening" must
still read "Opening" in Thai — the dictionary knows that word, and without care
it would rewrite somebody's page. So the meet's name, its tagline, every block
heading, the news, the captions, the session names and the results themselves
are marked as data, and three checks in the suite keep them that way.

## Competitions

Training camps are ordinary orders. A sanctioned competition is switched on
separately and carries what a sanctioned event needs:

- **A meet says which sports it runs, and the screens follow.** Swimming, open
  water, diving, artistic, water polo, masters — ticked when the meet is
  created and changeable afterwards on its overview. The tabs a meet shows are
  decided by that, so a swimming championship is not offered a water polo draw
  or an open water course to lay out. It used to be inferred from whatever
  events happened to exist, which is why every meet was offered everything:
  nothing had ever been asked, so nothing could be answered. A meet created
  before the question existed still knows what it runs, from the events it has.
  A sport with events on the programme cannot be unticked until those events go
  — dropping it would take the squad quotas and judge counts with it.

- **The meet says which rules it ran under.** Each competition records a rules
  edition — it defaults to *World Aquatics Competition Regulations, in force
  18 February 2026* and staff change it when World Aquatics amends them (they
  do so several times a year). It is shown to every team and on the
  scoreboard. Nothing in this code is validated against any edition: the
  standard programmes below are an editable starting point, not a claim of
  conformity, and the uploaded regulation is what actually governs a meet.
- **The regulation is the source of truth.** Staff upload the rules document,
  then set the event programme, the prices the regulation fixes, and the
  accreditation categories. No team can be invited until all of that is on
  file — the readiness list on the competition page says exactly what's
  missing.
- **The programme is a table you tick, not a list you type.** A regulation
  prints its programme as a grid — events down the side, age group and gender
  across the top, a star in every cell that runs — and the builder works the
  same way. Click an event name or a column heading to take a whole row or
  column, then add or remove the selection in one call. Mixed relays get their
  own column, because a mixed relay is one event (two of each), not a men's and
  a women's side by side. An event somebody is already entered in is never
  removed by a bulk action.
- **Age groups belong to a discipline.** Swimming and diving rarely band the
  same way and artistic often bands men and women differently, so each band
  carries its discipline, its ages, the birth years the regulation prints
  beside them (which is what an entry is actually checked against) and whether
  it applies to one gender or both. Bands can be added at any point.
- **Events carry their programme number.** Meets number events so the start
  list, the entry form and the result sheet agree — Thailand Masters runs 101
  for the men's and 102 for the women's, SEA Games simply 1 to 20. Numbering
  pairs the two genders of a race onto consecutive numbers.
- **Relays band on the combined age of the team** as well as by age group.
  "Total age not exceeding 61 years" is enforced when the entry is made, with
  the arithmetic shown — *"with Jonas Lee (37) this team would be 70"* — rather
  than discovered on the day. Age-group entries are checked against the birth
  years the regulation prints.
- **Artistic swimming totals its routines.** A medal there is decided on the sum
  of several routines — duet is technical plus free, team adds acrobatic, the
  younger groups add figures — so routines import as their own rows and the
  total is written as the event that takes the place and the medal.
- **Two ways to rank the teams.** Most championships count gold medals, then
  silver, then bronze, then records broken. Thailand Masters runs a points
  table instead: 18 for a win, 25 if it breaks the national record, down to 1
  for eighth, with relays doubled. Both ship, chosen per competition.
- **Whole championships come as templates.** The 12th Asian Age Group
  Championships 2026 ships as one: 12 age groups with their birth years, the
  squad ceilings, and all 118 swimming events exactly as its Rules &
  Regulations print them — 800 and 1500 Free, 400 IM and the 4 × 200 Free
  Relay for the two older groups only, both genders. Apply it, then edit.
  The standard World Aquatics programme for any of the six disciplines is
  still one click away.
- **Registration comes in parts, each with its own window.** A championship
  asks for a rough headcount and a room count first, then names against events,
  then who sleeps in which room, then flights — intent, entry by numbers,
  accommodation, final entry, team list, rooming, travel. Each part opens and
  closes on its own dates, the ordering the regulations imply is enforced
  (names can't be due before the numbers are in; rooming can't run before the
  rooms are booked; travel has to close a fortnight out), and a part left
  unscheduled never blocks anyone. Teams see what is open, what has shut, and
  what is still to come.
- **A closed form can be reopened for one team.** Injuries and changed flights
  don't wait for deadlines: the team sends the reason, the OC grants or
  declines, and a grant puts that team — and only that team — back in, with an
  optional end date. The organisers are never locked out of their own meet.
- **Each federation gets its own reference code.** Issuing it emails the team
  a link that opens their own registration; the code works once.
- **A passport fills its own form in.** Every passport carries a
  machine-readable zone: two lines on the bio page, defined by ICAO 9303, with
  check digits on the number, the dates and the line as a whole. Paste those
  two lines — or upload a PDF that has a text layer — and the given and family
  names, passport number, issuing country, nationality, date of birth, expiry
  and gender come back filled in, with the check digits *verified* rather than
  assumed: a digit out of place is reported, not silently accepted. Nothing is
  saved until somebody accepts it, and every field stays editable.

  No OCR engine is bundled, because the portal's whole dependency list is Flask
  and PyJWT and it should stay that way. Set `PORTAL_OCR_CMD` (e.g.
  `tesseract {input} stdout --psm 6`) and photographed passports are read too;
  without it, typing the two lines works just as exactly.
- **Flights read off a boarding pass.** A team's travel arrives as thirty
  forwarded emails, each one retyped. Two of those shapes can be read instead.
  The string under the barcode on a boarding pass is a published fixed-width
  format (IATA Resolution 792) and reads exactly — the same job as a passport's
  machine-readable zone, which is already done here — giving the flight, the
  route, the booking reference and the date. A line out of an itinerary email
  ("TG403  15 Jul 2026  BKK 08:25  SIN 11:50") is not a standard at all, so it
  is offered as a best reading to check rather than trusted. Say whether it is
  the arrival or the departure, because a boarding pass does not know why
  somebody is flying, and every field stays editable.
- **Teams register themselves.** Athletes and officials by accreditation
  category (pasted in as a list, then filled out), accreditation photos and
  passport copies, dates of birth, arrival and departure flights, entries —
  an athlete can be in as many events as the programme allows, with seed
  times normalised the way Lenex writes them. A live checklist shows both
  sides what is still outstanding, and submitting hands it to the organisers,
  who approve it or send it back with a reason.
- **Categories say who may assign them, and what every letter means.** A team
  names its own people — athlete, head of delegation, team manager and
  assistant, head coach and coach, team medical, team support staff — and an
  accompanying judge or referee where the discipline allows one (artistic
  swimming, water polo and diving; a swimming team needs the OC to open it).
  Everything else is the organising committee's to issue: technical delegate,
  international technical official, technical controller (artistic only),
  national technical official, and OC security, support staff, volunteers,
  liaison and medical, plus media and guests. Team medical and team support
  staff reach the same medical and team areas as the OC's own staff but not the
  media or hospitality areas. Every zone and entitlement travels with its full
  wording, on the staff side and the team side alike, so nobody has to know
  what FOP or DC stands for to read a card.
- **Withdrawals cost what the regulation says they cost.** "Withdrawals may be
  done during the Team Managers' Meeting. An administrative fee of 15 USD shall
  be imposed for each withdrawal after the Team Managers' Meeting. Team
  Managers must present withdrawals to the Championship Referee no less than
  one (1) hour prior to the start of the championship start time of the day. A
  penalty fee of 30 USD shall be imposed for no shows. The administrative fee
  and penalty fee shall be waived if the swimmer produces a valid medical
  certificate." Every number in that paragraph is a setting: when withdrawals
  stop being free, how much notice the referee needs, the administrative fee,
  the no-show penalty, whether a medical certificate waives them, and whether
  the withdrawal is sent to the referee or the technical delegate (diving) or
  the competition manager. Artistic swimming wants two hours instead of one,
  and the masters rules treat a withdrawal from one event as a withdrawal from
  every event that athlete has that day — both are the same settings turned
  differently. A team withdraws its own swimmer and is told the cost before it
  confirms; only the organisers record a no-show. Pulling a whole team is
  charged to the federation, at one rate after entries close and a higher one
  after the draw, and taking it back puts exactly the entries it pulled back on
  the start list. The fee list comes out as a report for the finance desk.
- **A protest holds a deposit, and the decision decides where it goes.** "Any
  written protest must first be made and submitted by the Chef de Mission or
  Team Manager to the Technical Delegate within thirty (30) minutes after the
  end of the event in which the protest is generated, with the payment of a
  Protest Fee of USD 200.00 per protest. […] The protest fee shall be refunded
  if the protest is upheld; it will be forfeited if the protest is rejected."
  The window, the deposit, and whether protests go to the referee or the
  technical delegate are settings. The window is timed from **when the event
  ended**, not from when the protest was typed, so a late one is marked late
  rather than quietly accepted. The grounds are the four the regulations list
  — the rules were not observed, conditions endanger the competition or the
  athletes, a ruling by an official, an athlete's eligibility — and a protest
  **against a decision of fact is refused outright**, in the regulation's own
  words, instead of being taken and then thrown out. A rejection cannot be
  saved without its reasons, because the team needs them to appeal.
- **Appeals go to the Jury of Appeal, and stop there.** A rejected protest can
  be appealed within the window counted from the written decision; the appeal
  is filed under the protest it is against, carries no second deposit, and
  there is no appeal against an appeal. Each team nominates its own
  representative to the jury off its own team list, where the technical
  delegate chairs it. Upholding a protest returns the deposit, rejecting it
  forfeits it to the organising committee, and the finance desk pulls the
  whole lot — withdrawal fees, no-show penalties and protest deposits — as one
  report.
- **An event that did not fill is cancelled properly.** Set a minimum — for the
  meet, or on one event — and the organisers can see at a glance what is short
  and who is entered in it. Cancelling does the three things the regulation
  asks for at once: the event closes, every affected team is told which of
  their events went, and the entry phase reopens for exactly those teams for
  exactly the grace period ("given 3 days to resubmit alternate entries"). The
  shortfall is written onto the event, not just a flag, and the technical
  delegate can put it back. Where a championship runs the **minus-one rule**,
  an event pays one fewer medal than it had starters — three swimmers, two
  medals.
- **The technical panel is a roster of its own.** Every regulation prints the
  same table before the programme — technical delegate, chairperson and
  vice-chairperson of the panel, referees, starters, chief finish judge, chief
  inspector of turns, inspectors, chief timekeeper, timekeepers, judges of
  stroke, clerk of course, recorder, announcer, technical controller — each
  with the person's federation and their licence grade. Paste that table in
  and it is read the way the regulations write it: the function column is
  matched on its wording ("Chief Inspector of Turns", "CIT", "Inspector of
  Turns" are three different rows), the grade column on World Aquatics gold,
  silver and bronze, continental, national, club or trainee, and a licence
  with an expiry date is flagged when it has run out before the meet. The
  panel is then accredited in one action — the technical delegate on a TD
  card, a neutral official on an ITO card, an official from the host
  federation on an NTO card — and from there they are participants like
  anyone else: zones, entitlements, a photo and a printed card.
- **The judges a team owes are tracked, and not sending one costs money.**
  "Each team must send a minimum of one and a maximum of two judges to
  participate. If a team fails to send judges, the organizing committee will
  arrange for judges them and charge 500 USD." Water polo asks for one per team
  per gender — two obligations, not one, so a team that brought two referees of
  the same gender has still met only half of it. Artistic swimming asks for
  two; the Asian Age Group for one judge *or* a technical controller. Set the
  minimum, the maximum and the charge beside each discipline's squad limits,
  and the portal says which teams are short and why. Raising the charge puts a
  priced line on that team's own invoice, and naming a judge later takes it
  straight back off — a team's judges are simply the people on its own list
  carrying a judging accreditation, so nothing is entered twice.
- **Squad limits are optional, and count the way regulations write them.**
  Leave a limit blank and nothing is enforced. Where a regulation sets one —
  "Swimming: maximum of 50 participants, including 6 officials" — athletes and
  officials count against the same ceiling, with an optional sub-cap for
  officials on top.
- **The card design is the OC's, and prints properly.** Staff upload the
  artwork — SVG, PNG, JPEG or PDF — for the front, and either the same file on
  the back or its own. Vector stays vector: nothing is re-encoded, so what the
  designer supplied is what the printer gets. Artwork is scaled to fill the
  card, fitted inside it, or placed by hand, with a bleed setting for trimmed
  stock.

  Finished cards come out two ways. **Print-ready PDF**: one page per card at
  the exact millimetre size of the stock, bleed and trim marks included, the
  photo embedded at its original quality and the barcode drawn as vectors so it
  scans at any resolution. **Card-bureau package**: a zip with `cards.csv` (one
  row per card, naming each photo file), the photos, the print PDF, the
  artwork as supplied, and a README explaining the lot — which is what a card
  manufacturer asks for. Either can be pulled for every card or one team.
- **Accreditation cards.** Cards print at real stock sizes — CR100
  (98.5 × 67 mm), A6 or credit-card — in portrait or landscape, with the
  photo, the category band in its own colour, the access zones that category
  opens, the entitlements it carries, a serial and a Code 128 barcode drawn
  as inline SVG (no library, no image files). What a card opens is copied on
  to it at issue, so editing a category later never silently changes a card
  already round someone's neck. `/gate.html` checks a card by scanning or
  typing its number, without signing in, and shows only who it is, what it
  opens and whether it's still valid.
- **Results come out of the scoring system.** Whatever the discipline was
  scored on, its export loads straight in — see below.
- **The team's booking and their entries are one engagement.** Redeeming the
  code opens a booking order, so rooming, transport, invoicing and payment all
  work exactly as they do for a camp — and entry fees land on that order when
  the registration is submitted.
- **Each team is invoiced on its own.** A federation comes for one meet, not
  on monthly billing terms, so a delegation is billed separately: one invoice
  per team per competition, referenced `INV-TAO27-SGP-001`, dated to the
  competition and due by the entry deadline, made out to the team whether or
  not it exists here as an organisation. Their own page shows the invoice, the
  receipts issued against it and the check code on each; paying the booking
  settles the invoice.

### Open water

Open water was on the programme as an event code and nothing else, and a sea
race is not a pool race. Everybody starts together, swims laps marked by buoys,
feeds from a pontoon and is judged across a finish. What the organising
committee has to be able to produce afterwards is the course it set, the water
it measured, and the safety cover it had on the water — and those were on a
clipboard on a beach.

- **The course** is laps of a distance with turn buoys, and the portal checks
  the arithmetic: five laps of 2,000 m is a 10 km race, and four of 1,000 m is
  flagged against a 10 km event rather than quietly accepted. The start is a
  mass start, a beach start, from a pontoon, or rolling by groups.
- **The water temperature is the reading that stops a race.** It is measured in
  the middle of the course at 40 cm, and every reading is kept — the one that
  stopped a race is part of the record of the race, so a later one never
  overwrites an earlier one. Each reading comes back with what it meant in the
  referee's words: below the minimum or above the maximum and the race cannot
  be held; below 18 °C and wetsuits are compulsory; below 20 °C and a wetsuit is
  the swimmer's own choice; above that and there are none. The World Aquatics
  figures are the defaults and every one of them is editable.
- **The safety cover is checked against the field.** One craft per so many
  swimmers, against the number actually entered: eight swimmers at one per two
  needs four boats, and a race that has three is not ready to start.
- **Feeding** — from which lap, how many stations, how many feeders a swimmer
  may have.
- **The official classification is not the order across the line.** "The best
  records of, only, two swimmers of each NFs will be considered in final Result
  and Ranking" — so a federation's third finisher comes out and everyone below
  moves up. "The time limit will be 30 minutes for 10km events" — so whoever is
  still swimming when that expires is not classified. Both are settings, both
  list who they excluded and why, and the order across the line is kept beside
  the classification rather than being overwritten by it.
- **It all prints**: the races with their courses and cover, every water reading
  with what it meant, and the classification beside the finish order.

### The duty roster

The officials roster knew who was appointed and what they were licensed for,
but nobody was on a position. A meet appoints a panel for the week — the
Thailand Age Group 2026 list is seventeen people: three referees, two starters,
four judges of stroke, one of everything else — and then rotates them across a
dozen sessions. That rota was being worked out on paper the night before.

- **What a session needs is a setting.** The sport's own shape is the default —
  a referee, a starter, a chief finish judge, a chief inspector at each end, a
  chief timekeeper, a timekeeper and a turn judge per lane, four judges of
  stroke — and a ten-lane pool gets ten of the per-lane ones. Set it once for
  the meet (a meet with automatic timing appoints no timekeepers) and every
  session follows, or give one session its own.
- **Build the rota and it fills from whoever is appointed to each job**, taking
  whoever has done the fewest sessions so far, so nobody works twice as hard as
  the person beside them. Tick the box and it will use anybody licensed for the
  position when there are not enough of the appointed ones.
- **Nobody is put in two places at once** — but a chief timekeeper who does the
  morning heats does the evening finals too, which is how a panel of seventeen
  covers four days. So a clash is two sessions that *start together*, not two on
  the same day. Put somebody on both by hand and the sheet says so rather than
  refusing: the referee decides.
- **A rebuilt rota leaves alone anybody who was put on a position by hand.** It
  is a proposal; the referee signs it off.
- **A position that asks for a licence says so**, and somebody below the grade
  is flagged on the sheet rather than quietly accepted.
- **Confirm people on the morning, mark them absent when they do not turn up**,
  and the position reopens.
- **The duty sheet prints**: one line per position, session by session, with a
  page of what is still vacant and a page of how many sessions each official
  has been given.

### Training pools

> *"FCI-01B  Training Facility  Pool (Swimming) — Assumption University  330 USD/Day
> FCI-02B  Training Facility  Pool (Swimming) — Thammasat University  20 USD/Person/Day"*
> — the organising committee's own price list
>
> *"Local Transportation … between hotel and the swimming training venues, as
> shuttles, free of charge for all athletes and team officials."*
> — Thailand Age Group Swimming Championships 2025, clause 13

The portal has been selling training since the price list went in, and never
once said which team is in which lanes at what hour. Thirty federations turn up
to a pool with eight lanes and somebody sorts it out on the deck.

- **A pool is lanes × hours.** Each one carries its lane count, its opening and
  closing times, how many swimmers a lane holds, and how far it is from the
  hotel — which is the figure the transport plan needs.
- **Lanes come from the squad, not from the request.** About eight to a lane is
  what circle swimming holds, so a team of twenty-five gets four lanes whether
  or not its manager asked for six. Rounded up, and never nought: a team of one
  still occupies a lane.
- **No instant may claim more lanes than the pool has.** What is counted is the
  peak across a span, not the total booked that day — two teams in the morning
  and two in the afternoon is four slots and never more than two lanes-worth at
  once. Spans are half-open, so a session ending at 08:00 hands over to one
  starting at 08:00 rather than clashing with it; testing them as closed would
  refuse every back-to-back pair a pool timetable is made of.
- **Whoever was given the latest water goes first tomorrow.** A team that asked
  to be early is placed before one that did not, but *inside* every group it is
  fairness that decides — the same rule the duty roster uses, and here for the
  same reason: nobody minds an early slot, everybody minds always having it.
  Sorting a group by squad size instead hands 06:00 to the same federation all
  week, which is the unfairness the rule exists to stop wearing a different hat.
- **A slot fixed by hand survives a replan.** The plan is a proposal until
  somebody has a reason to overrule it; after that it is a fixture.
- **The sheet re-checks itself.** The allocator never overfills a pool, but
  slots can be moved by hand afterwards — and the whole point of a plan is that
  somebody is allowed to overrule it. So any instant over the lane count is
  reported rather than trusted, one line per clash rather than one per slot in
  it.
- **Anything the water could not hold is named**, with the day and the window
  it needed, rather than silently dropped.

The pool sheet prints in all three formats — the timetable, what each team
asked for, the pools with their lane-hours booked against lane-hours available,
and anything over the lanes.

### Qualifying times

> *"11.3 Qualifying time for every foreign swimmer."*
> — Thailand Age Group Swimming Championships 2026, Awards

An entry time has been stored since entries were built and nothing ever checked
it against anything. A championship publishes a table of standards, and a
swimmer who has not been under one does not get a lane.

- **The standards are published the way the regulation publishes them** — per
  event, or by distance, stroke, gender and age group with a blank field
  matching anything, so a table given as "200 m, all strokes, Group 1" is
  entered once rather than six times. A standard named against one event beats
  a general one.
- **A standard says who it binds:** everyone, foreign swimmers only, or host
  swimmers only. "Qualifying time for every foreign swimmer" is a real and
  common shape — the host's own age-groupers swim on selection, visitors swim
  on a time. A swimmer with no country on file is bound rather than waved
  through, because the committee would rather be asked.
- **A time counts for a window** — twenty-four months unless the meet or the
  standard says otherwise — and one swum outside it is reported as too old
  however fast it was, with the meet and the date it came from on the record.

**The pool is the interesting part.** A short-course time is faster than the
same swimmer's long-course time, and the two regulation documents on file are
exactly that: one meet in a 50 m pool and one in a 25 m pool, each with its own
table. A time from the wrong pool is **not converted here**. Every conversion
factor in circulation is an average over a population, and applying one to a
named swimmer to decide whether they may race is a guess wearing a decimal
point.

But the bias runs one way, which makes half of each mismatched comparison
rigorous:

| Time swum in | Standard set in | What can be concluded |
|---|---|---|
| the same pool | the same pool | decisive either way |
| a 50 m pool | a 25 m pool | **under** is proof — their slower time is already inside it |
| a 50 m pool | a 25 m pool | over proves nothing; their short-course time may well be under |
| a 25 m pool | a 50 m pool | **over** is proof — even their flattered time missed |
| a 25 m pool | a 50 m pool | under proves nothing; the pool flattered them |

So a mismatch decides one way and says *"cannot be decided from this time"* the
other, which sends a team manager to find the right time rather than sending a
swimmer home on a factor somebody made up. A verdict that does hold across two
pools says which pool settles it, because "outside it" reads like a plain
comparison somebody will argue with.

**And the committee can always waive it, on the record.** Every championship
does — a universality place, a federation with no ranked meet to swim at, a
time lost to a timing failure. The waiver carries a name and a reason, it is
refused without one, and the entry then reads *waived* rather than *qualified*,
because what matters is that it was a decision somebody signed rather than a
check that quietly did not run.

The registrar's sheet prints in all three formats, the unsettled entries first,
with the published standards and a tally behind them.

### Meals and dietary requirements

> *"Room Rates are inclusive of 3 Meals package/day (Breakfast, Lunch,
> Dinner)."* — 12th Asian Age Group Championships 2026, Accommodation

The rate says three meals a day. What the hotel actually wants, four days
before anybody lands, is a number per meal per day — and that number is not
heads × days.

- **The first and last day are counted honestly.** A squad landing at 22:40
  does not eat dinner that night; one leaving for a 06:00 flight does not eat
  breakfast. Each service has an opening and closing time, and somebody is at
  the table only if they are settled before it closes and have not left for the
  airport before it opens. The settling allowance is the airport run the
  transport plan already knows how to time, plus the drive and check-in;
  the leaving allowance is the same figure the transport plan works back from
  for a departure. Counting the two ends in is how a meet pays for four hundred
  uneaten covers; counting them out by guesswork is how twenty people find
  nothing laid out.
- **Everybody is fed for their own stay**, from their flights where the portal
  has them and the meet's dates where it does not — a team arriving two days
  early to acclimatise is two more days of breakfast.
- **A date nobody can believe is not believed.** A flight eight months outside
  the meet is a typo, and acting on it means ordering two hundred and sixty
  days of breakfast. Anything outside the meet's dates plus a week either side,
  or a departure before its own arrival, falls back to the meet's own dates —
  and that person is **named on the sheet with what is on file**, because the
  answer to a date nobody can believe is to go and ask.

**What the kitchen cooks** comes out of the `dietary` field, which has been
collected on every participant since the first version and never once counted.
It is free text, and free text is right at the point of collection: a team
manager should be able to write *"severe peanut allergy, carries an EpiPen"*
without hunting for a checkbox. It is wrong at the point of catering, where
somebody has to cook to it. So:

- **The text is read into the requirements a kitchen works in** — halal, kosher,
  vegetarian, vegan, no pork, no beef, gluten free, no dairy, nut allergy, no
  seafood — and two requirements in one line are both read, because *"halal, no
  seafood"* is the normal case and reading only the first half is worse than
  reading neither: the person looks handled.
- **A requirement another already covers is not counted twice.** Halal is not
  also counted as no pork; a sheet saying 40 halal and 40 no-pork for the same
  40 people gets 80 special meals made.
- **"None" is an answer, not a requirement.** Forty people who wrote *none*,
  *N/A* or *nil* stay off the kitchen's list, because a real allergy gets lost
  among them.
- **Anything it cannot place is listed by name and quoted verbatim**, never
  folded into an "other: 4". A caterer can work with *"Somchai Pattanakit —
  severe peanut allergy"*. Nobody can work with *"4 other"*. The words as the
  team wrote them sit beside every requirement on both the page and the printed
  sheet, so the count is a guide and the sentence is the instruction.

The sheet is one row per service — date, meal, covers, standard, then a column
per requirement — which is a column a caterer can run a finger down. Somebody
can want two things at once, so the requirement columns are meals to make and
do not add up to the cover count; the sheet says so rather than leaving a
kitchen to work out why its columns disagree.

### Visas, and the invitation letter

> *"If and when needed, the federations may request the Organizing Committee for
> an invitation letter to participating federations, including the names of
> their delegates, to assist in the visa application process."*
> — 12th Asian Age Group Championships 2026, Visa Information

Two different jobs, and the portal keeps them apart on purpose.

**The part it can be certain about** is arithmetic on data already on file, and
it is checked for every traveller:

- **A passport must be six months clear of the end of the stay.** That is the
  regulation's own figure and the one airlines enforce at check-in, so a
  passport that expires inside it is a blocker whatever route the traveller is
  on. Counting back from the expiry rather than forward from the stay means the
  message can name the date the passport stops being good enough, which is what
  a federation needs in order to renew it in time.
- **Six months means calendar months**, the way a consular officer counts them:
  six months before 31 August is 28 February, and 29 February in a leap year.
- **The stay is the traveller's own flights where the portal has them**, and the
  meet's dates where it does not. Their flight wins outright rather than being
  merged with the meet's — a swimmer who flies home on the Tuesday of a
  fortnight's meet is in the country until Tuesday, and stretching that to the
  closing ceremony fails a passport that is perfectly good.
- **A stay longer than the route allows** is a blocker too: fifteen days on
  arrival does not cover a three-week training camp. Days count both end days,
  the way immigration stamps them.
- **No nationality and no passport number are blockers**, because there is
  nothing to apply with.
- **Somebody who still has to queue at a consulate is never "clear".** The
  portal cannot know the application has been made, and calling that nothing
  outstanding is how a delegate gets missed. They carry the date to apply by —
  eight weeks out, so a refusal still leaves time to fix.

**The part it cannot** is which nationalities are exempt, and for how long. That
is the Ministry of Foreign Affairs' business, it changed twice in 2024 alone,
and a portal that hard-codes it is quietly wrong the first time it moves. So the
route table is **the organising committee's own data** — every line carries the
date it was last checked and where that came from, and staff edit it from the
page. It arrives seeded from the regulation's own figures for the federations
whose route is not in doubt, and **a nationality nobody has filled in reads as
"not on file — ask the embassy"** rather than being guessed at. A blank sends a
team manager to the one office that can answer; a wrong row sends them to an
airport.

**The letter** is the thing the regulation actually names. A federation asks for
it from its own page; the organising committee issues it, which mints a
reference an embassy can quote back — `SEAAG/MAS/001` — and that reference never
moves afterwards. It prints as an A4 letter naming the meet, the venue, the
dates and the period of stay, over the committee's signature, with the delegates
listed overleaf: name as in the passport, date of birth, nationality, passport
number and expiry, in the order a visa form asks for them. The names are set
from the spelling already on file rather than retyped, which is the whole point
of having them on file — a letter that spells a name differently from the
passport is a letter that gets the application refused. A letter still sitting
as a request has no reference and will not print.

The visa sheet prints in all three formats, blocked travellers first, with a
page of the routes counted and a page of every letter and its state.

### Transport

Flights were on file — the boarding-pass reader has been putting them there
since it was built — but meeting them was somebody's spreadsheet. Every team
sends its arrivals, they land in clumps across a day and a half, and somebody
has to turn three hundred landing times into a list of buses with a driver, a
pickup time and a passenger list.

- **Build the plan and the flights group themselves into runs.** Flights into
  the same airport landing within an hour of each other share a vehicle; the
  next clump gets its own. The window is a setting, so a meet that would rather
  wait ninety minutes and send one bus can.
- **Airport first, then time.** A flight into the other airport landing between
  two into this one used to split a run that should have held — Don Mueang at
  09:40 would break up the pair into Suvarnabhumi at 09:20 and 09:55. The
  flights are bucketed by airport before anything is compared.
- **The fleet is the smallest one that seats them**, fewest vehicles first and
  then fewest empty seats: eleven people go in a minibus rather than a coach,
  two in a car, and forty-six in a coach *and a car* rather than two coaches.
  Name a vehicle type and that is what is sent.
- **A run leaves 45 minutes after the aircraft lands**, not at the landing
  time, because that is what goes on the driver's sheet — bags and immigration
  come first. A departure run works backwards from the flight instead.
- **Rebuilding leaves the runs already confirmed with the operator alone.** The
  plan is a proposal until somebody rings the bus company; after that it is a
  booking, and a rebuild routes around it.
- **A run carries a vehicle and a driver, a plate, a meeting point and a
  note**, moves through planned → confirmed → on the road → done, and can be
  cancelled without losing who was on it.
- **Anybody the plan did not pick up is listed** under "Nobody is meeting
  these", which is the line that matters at 6am: a flight with no run against
  it is a team standing at arrivals.
- **The transport sheet prints** — one page per run with its passengers, and a
  page of the flights nobody is meeting — in all three formats.

### The public scoreboard

A championship exists to produce a result, and the result is public: it goes on
a board by the pool, into a press pack, onto a screen, and to families in
another country watching a stream. Until now it was behind a login, which meant
the one thing everybody wants was the one thing only registered users could
read.

`/scoreboard.html` needs no sign-in. It lists every meet whose results have been
published and, for one of them, the results by event, the medal tally, the
records broken, the start lists and the timetable. There is a search, so a
parent can find one swimmer.

What it shows is what a scoreboard shows — **a name, a team, a time, a place** —
and deliberately nothing else. Every other thing the portal holds about a person
(their date of birth, their passport, their room, their flight, what their
federation was invoiced) stays behind the login it has always been behind; the
test suite checks the public result carries no key outside that list, so adding
a field to the internal result never quietly publishes it.

A competition whose results are not published answers **404, not 403** — whether
an unpublished meet exists is not something an anonymous caller needs to be able
to find out.

At championship scale, signed out: the whole board of 1,064 results across 96
events is 19 ms, the medal tally 11 ms, every start list 9 ms.

### The record book

Records used to be held per competition, so a federation running the same
championship every year retyped its record book each time, and a record set at
one meet was invisible at the next.

- **A record with no competition against it is a standing one.** It applies
  everywhere, and a new competition measures against it without anyone typing
  anything: the national book, the continental book, whatever the organisers
  keep.
- **Nothing rewrites the book on its own.** A swim that beat a mark is flagged
  the moment it is filed, because that is what the scoreboard needs. The book
  changes only when somebody signs it off — the commonest reason a record falls
  is a mistyped time, and a book that rewrites itself from one is harder to
  repair than one that waited.
- **What this meet did to the book is a list you tick through**: the record, the
  swim that beat it, the mark it beat and who held it, and by how much. A record
  falls once even if three swimmers went under the old mark in the same race —
  the best of them takes it.
- **Eligibility is worked out per record, not per type.** A Singapore national
  record and a Thai one are both "NR", and a swim eligible for one is not
  eligible for the other, so a swimmer never takes a book they are not in.
- **Ratifying supersedes rather than overwrites.** The old mark stays, linked to
  the one that took it off, so a line of the book reads as a progression: who
  held it, what they did, where and when, and what beat it years later.
- **The book outlives the results it was read off.** Results are re-imported,
  corrected and undone all the time; a record survives all of that.
- **It prints** as three sheets: the book as it stands, whatever is waiting to be
  ratified, and every mark that has ever been superseded.

### Medal ceremonies

A technical handbook writes ceremonies into the running order between events —
"102 200M Butterfly W / Medal Ceremony 101 / 103 100M Freestyle M" — and
sometimes two or three share one ("Medal Ceremony 212 & 213"). The protocol
team runs each off a sheet saying who stands where and who presents, and that
sheet was being retyped from the results every evening.

- **The podium is read off the medals already awarded**, never recomputed, so
  the ceremony sheet and the medal tally cannot say different things.
- **A ceremony can cover more than one event**, the way the handbooks write
  them, and an event is awarded once — attaching it to a second ceremony is
  refused.
- **A ceremony for an event that has not been raced says so** rather than
  printing an empty podium: "has no result yet", "was cancelled", "has a result
  but no medals decided yet".
- **The whole running order plans itself**: one ceremony per event whose medals
  are decided, in event order, slotted into that event's session. Run it again
  as more events finish and it only adds the new ones.
- **Marking one held stamps the time**, so the log of what actually happened
  does not depend on anyone typing it.
- **The minus one rule.** "Only 3 entries for each event per country. However,
  only the top 2 ranked swimmers per Federation are allowed to the award podium
  (a minus one rule)." That is a cap on how many of one federation may take a
  medal, and it is applied where medals are decided rather than on the ceremony
  sheet — so the tally moves with it. The swimmer it costs a medal is listed
  with the reason; a swimmer who finished outside the medals anyway is not,
  because the cap did not cost them anything. The other reading of the same
  rule — "for event with 3 entries, the event will proceed with a minus one
  rule for the award of medals", meaning one fewer medal than there were
  starters — is a separate setting, because the same document says both and a
  meet uses one or the other.
- **The protocol team's sheet prints** with the running order, the podium for
  each event, who presents, and a second page of every ceremony that is not
  ready yet and why.

### Certificates

"Certificate of participation will be given to all swimmers." "Certificate of
Recognition will be awarded to all new record holders." Both are usually
printed from a template with the names pasted in, which is where the spelling
mistakes come from — and every name is already on file with the passport
spelling, as is every placing and every record.

Five kinds come out of what is already there: **participation** for every
accredited athlete, **achievement** for every medallist with the event and the
placing, **a diploma** for the first eight of every individual event — "diplomas
will be presented to the first eight swimmers in ALL individual events", which
is five more people per event than the medals reach — **recognition** for every
new record holder with the record and the mark, and **appreciation** for the
technical panel with the function each of them held. Each prints as one A4
landscape PDF, one page per certificate, for the whole meet or one team.

Upload the organisers' own design as a JPEG at A4 landscape and it becomes the
background, embedded exactly as supplied rather than re-encoded; with no design
the certificate still prints, plainly, inside a ruled border. Signature lines
are whatever is typed into them.

### Doping control

Every one of these regulations has the same paragraph: *"Urine and blood
samples will be collected during the Championships for the purpose of doping
controls […] The operations will be supervised and coordinated by Doping
Control Agency of Thailand (DCAT)"*, and the SEA Games handbook adds that *"the
Test Distribution Plan and criteria for athlete selection for each sport will
comply with the Doping Control protocol established by SEAGF and WADA."*

**The testing belongs to the anti-doping organisation, and so does every sample
and every result — none of that is kept here and none of it should be.** What
the organising committee owns is the logistics, and that was being kept on a
clipboard:

- **The plan**: the anti-doping organisation, where the station is, how many
  tests are planned, and the selection criteria — how many top finishers per
  event and how many drawn at random.
- **Selection against those criteria**, off the result: the top finishers come
  straight from the placings, the random ones are drawn from everybody else who
  actually swam, and somebody already selected from that event is not selected
  twice. The draw takes a seed and is reproducible from it, because an
  unrecorded draw cannot be shown to have been a draw. An athlete can also be
  named outright with the reason on the record.
- **Notification and chaperone**: who told them and when, who chaperoned them,
  when they arrived, and which team official came with them — the team is
  notified automatically, because a team official has to accompany the athlete.
- **Where it stops**: "handed over to the testing authority", with the kit
  reference and nothing more.

Staff only, all of it, including the report — a team cannot read the log or
pull it.

### Meetings

"Team Managers meeting will be held at 2:00 P.M. (Local Time), 2nd April 2026.
Location: Meeting Room, Sports Authority of Thailand, Aquatics Center, and via
Zoom Meeting. (Thai language format). The clubs must send a team manager or
representative. **If a club fails to send a representative, they are considered
to have accepted all agreements and practices made at the meeting.**"

That last sentence is why attendance has to be recorded rather than remembered:
it decides whether a team can argue afterwards. So a meeting carries when and
where it is, the joining link and the language, its agenda, and a roll of
**every registered team** — not just the ones who came, because the absentees
are the point. A team that was not represented is marked as bound by what was
agreed without it.

Minutes are the organisers' until they circulate them, and circulating them
tells every team — the absent ones being told, in as many words, that what was
agreed stands for them too.

The team managers' meeting is also the occasion for two things the portal
already knew about: **withdrawals stop being free at it** and **the draw is
made at it**. Tick those on the meeting and the withdrawal settings follow,
rather than the same date being typed in twice.

### The timetable

Events carried a date and a number but no clock, so a withdrawal deadline had
to assume nine in the morning and a start list had nothing to print above it.

A **session** is the missing row: a day, a number, a start time and the events
that run in it, in the order they will be swum. Give it a start time and the
warm-up window fills itself in the way the regulation words it — "the
Competition and Warm-Up Pools will be available for warm-ups one and the half
hour before the competitions commences. The competition pool will be closed
fifteen (15) minutes before the beginning of each session" — both intervals
being settings, because not every meet uses ninety and fifteen.

Move a session's start and everything in it moves with it, **including the
withdrawal deadline**, which is the point: the deadline reads the timetable
rather than a guess. An event that is not in any session still runs; the
timetable just does not say when, and says so plainly rather than pretending
otherwise. The whole meet prints as a programme — sessions down the page with
their warm-up and start times, events inside them — in CSV, Excel or PDF.

### Reading the programme out of the regulation

Every regulation prints its programme as a table, and there are two shapes. The
ticked matrix — events down the side, age groups across the top with a
boys/girls pair under each band:

```
EVENTS        || 17 - 18 || 15-16 || 13-14
              || B || G  || B || G || B || G
50 m Free     || * || *  || * || * || * || *
800 m Free    || * || *  || * || * ||   ||
```

And the numbered list, which is the same information with the event numbers
already assigned:

```
Event No. || Event           || Group          || Gender
          ||                 || 3 || 2 || 1    ||
102       || 400M FREESTYLE  ||   ||   || ✔    || BOYS
```

Both were being retyped event by event, which for the 12th Asian Age Group's
118 events is an afternoon and several mistakes. **Paste the table in** — or
upload the page and let `PORTAL_OCR_CMD` read it, the same hook the passports
use — and it comes back as a programme to look over before any of it is
applied.

It reads the event however the document orders it ("50 m Free", "Freestyle
50 m", "400M FREESTYLE", "4 × 100 m Medley Relay (Mixed)"), keeps each age
band's wording exactly as printed while pulling the ages and birth years out
beside it, understands that "Open (prior to 2007)" is one bound and not a range
that would exclude everybody, reads "Total age not exceeding 61 years" as a
combined-age relay, and counts a mixed relay once per band rather than once
under each gender column it happens to be ticked in. Rows it could not read are
shown rather than dropped, because a footnote that looks like an event is
exactly the thing worth checking. Where a table has no boys/girls split it says
so instead of quietly producing a programme of open events.

Verified against the regulations themselves: the Asian Age Group's table reads
back as **118 events across three bands**, and the Thailand Age Group's as
**83 across five**, both matching the programmes reconstructed by hand from the
same documents.

### Start lists

Between entries closing and the first race sits the one job the portal could
not do: working out who swims in which heat and which lane. It has the seed
times already — "the individual best timings must be submitted with the
official entry form for lane allocation purposes" — so it does the arithmetic.

- **Lanes fill from the middle outwards**, the fastest swimmer in each heat
  taking the centre lane: 4, 5, 3, 6, 2, 7, 1, 8 in an eight-lane pool, 5, 6,
  4, 7, 3, 8, 2, 9, 1, 10 in a ten. That part is World Aquatics SW 3.1.2 and
  never varies. What varies is the order the heats run in, and that is a
  setting:
  - **Timed finals, slowest heat first** — "competitors shall be placed in
    graduated time order, from the slowest to fastest", so the fastest heat
    swims last.
  - **Circle seeded** — the World Aquatics way of running preliminaries: the
    three fastest go into the last three heats, one each, then the next three,
    so no single heat is stacked.
  - **Fastest heat first**, where a session has to close on the slower events.
- **Heats are filled evenly** and the odd swimmers go into heat one, so nobody
  is ever left swimming alone in the last heat. An entry with no time seeds
  last, behind every time.
- **A final is seeded off the heats**, with the cap some championships put on
  it: "should there be more than two (2) foreign swimmers who finish within the
  top (8) positions at the Heats, only the top two (2) fastest foreign swimmers
  would compete in the Final." The places a cap frees go to the next swimmers
  down, and the swimmers it kept out are listed with the reason rather than
  quietly disappearing.
- **A withdrawal takes that swimmer off the start list** — seed the event again
  and they are gone, which is the whole point of recording withdrawals before
  the session starts. The referee can also move anybody by hand, and a lane
  that is already taken is refused.
- **A whole session seeds in one go**, and the result prints as a start list in
  CSV, Excel or PDF — one sheet per session, the sheet the referee holds.

### Relay squads

A relay entry is not one swimmer, it is four in an order, and the order is what
the start list prints. Until now the portal knew a team was in the 4 × 100 m
medley relay and nothing about who swam which leg.

- **Legs are set on the entry**, either straight from the entry form or from
  the squad card on the team page, where the whole squad is reordered at once —
  because swapping two swimmers is one change to a team and two rows here.
- **Two swimmers cannot hold the same leg**, and a leg the relay does not have
  is refused: a four-person relay has legs 1 to 4.
- **Reserves are on the squad without a leg.** Most of the week that is the
  state a squad is in — everybody entered, the order not yet decided — and a
  half-filled squad is kept, just not called ready.
- **A mixed relay's makeup is checked where the regulation fixes it.** "2 Male
  and 2 Female" is a rule, not a preference, so three men and one woman is
  flagged on the card rather than accepted quietly. Only the codes the
  regulations actually use are enforced; a relay with no stated makeup is left
  alone.
- **The order reaches the pool.** The start list carries the four names in leg
  order in the lane, and so does the race card, so the referee has them at the
  blocks. The squad can be reordered up to the start, which is what teams
  actually do.

### Artistic swimming

The routines already summed into one event score — a duet adds its technical
and free routines, a team adds acrobatic as well — but nothing described the
routine itself, and since 2023 that is where the score comes from.

- **The coach card is the routine as declared**: the elements in order, each
  with its family and its difficulty from the published table. The card is a
  deliverable with a deadline, so the list that matters to the organising
  committee is not only what has come in but what has not — every team entered
  in an artistic event with no card filed is named.
- **It can be changed until 18:00 the day before the event**, which is what the
  handbooks say, and the deadline follows each event's own session rather than
  one date for the whole meet. After that the organisers can still change it,
  which is also what the handbooks say.
- **The score is execution + artistic impression + the difficulty actually
  delivered**, not the difficulty declared. An element performed but not as
  declared takes a **base mark** — worth nothing towards the difficulty, and
  leaving the rest of the routine alone. One not performed at all is worth
  nothing either. Penalties come off the total and say what they were for.
- **The working is kept beside the score** — `24.5 execution + 26 impression +
  8.3 difficulty = 58.8` — so a coach who asks can be shown rather than told.
- **A judged element is not rewritten by a later filing of the card.** What the
  panel wrote is not the team's to change.
- **The element table is published by World Aquatics**, is revised, and is not
  reproduced here — the same decision as the diving degrees of difficulty. The
  team copies the declared difficulty off their own card and the portal checks
  it is a number in the range the table spans.
- **It all prints**: every element with what it was declared at and what it
  did, the routines with their totals and their deadlines, and the cards that
  have not come in.

### Diving

Diving was on the programme and scored as if it were a swim: one number per
diver, imported from the scoring system, and nothing about how that number came
about. It is not one number.

- **A dive code reads itself.** The numbering system fully determines what a
  code means, so nobody types a description: `5253B` comes back as "Back
  2½ somersaults with 1½ twists, pike", `101A` as "Forward dive, straight",
  `6243D` as "Armstand back 2 somersaults with 1½ twists, free". A code that is
  not a dive is refused with the reason — a twisting dive missing its twist
  digit, a group that does not exist, a position letter that is not one of the
  four.
- **The degree of difficulty comes off the published World Aquatics table**,
  which is long, revised, and deliberately not reproduced here. The team copies
  it from their sheet; the portal checks it is a number in the range the table
  spans, so 2.4 typed as 24 is caught, and otherwise leaves the value alone.
- **The sheet is checked against the event**: how many dives it takes, from how
  many different groups, and any cap on the degrees of difficulty added
  together. Those are settings on the event, defaulting to the championship
  shape — six dives from five groups for men on the springboard, five from five
  for women — because age-group meets nearly always say something else.
  A sheet that is still short is kept and reported as not ready, because a team
  fills it in over days and should not lose what it has typed because the last
  dive is still being argued about.
- **A sheet follows the entry**, it does not replace it: the diver is entered in
  the event first, and the list of dives comes later — often not until the
  technical meeting.
- **The arithmetic is done here, not on paper.** Seven judges lose their two
  highest and two lowest marks, five judges lose one at each end, and the three
  that remain are multiplied by the degree of difficulty. Synchronised diving
  takes eleven: three judges on each diver's execution and five on the
  synchronisation, the high and low of each set struck, and the five marks left
  scaled by 0.6 before the multiply. A mark that is not a half point, or a
  panel given the wrong number of marks, is refused rather than averaged.
- **The working is kept beside every score** — `8 + 8 + 8.5 = 24.5 × 2.4 =
  58.8` — so a diver who asks how a score was arrived at can be shown rather
  than told a number.
- **A failed dive scores nothing and the diver does not get it back**, and it
  still counts towards how far through the sheet they are.
- **A sheet cannot be rewritten behind a dive that has already been dived.** The
  referee's marks are not the team's to overwrite.
- **The event is placed on the running total**, highest first, and the whole
  thing prints as a report: every dive, what it reads as, its degree of
  difficulty, the marks and what they came to, with a second sheet showing
  where the event stands.

### Water polo, and the other team sports

The portal handled individual events well and had nothing at all for a
tournament, so a water polo competition was being run on paper beside it. The
format is fully written down:

> "If there are four (4) or five (5) teams participating, they shall play in
> one (1) group with teams playing in a single round-robin league format. Three
> (3) points will be awarded for a win, one (1) for a draw, and zero (0) for a
> defeat. […] If there are six (6) or more teams participating, they shall be
> divided into two (2) groups […] The winner of one group shall play the runner
> up of the other group in semi-final 1 and the winner of the other group shall
> play the runner of the first group in the semi-final 2. The winners of the
> semi-finals will compete in a play-off […] The losers of the semi-finals will
> compete in a play-off and the winner will be awarded the bronze medal."

- **The draw follows those thresholds.** Four or five teams play as one group;
  six or more split into two. Seeded teams snake across, which puts the first
  seed in Group A and the second in Group B exactly as the regulation asks.
- **Every team plays every other once**, in balanced rounds, with an odd number
  of teams taking a bye and nobody nominally at home every time.
- **The table is points, then goal difference, then goals scored, then the
  match between the two teams** — which is the usual last word before a coin
  toss and is at least decidable from what is on file. A forfeit is a result,
  not a gap.
- **The knockout is built from the finished tables**, crossing the groups, and
  refuses to be built while a group match is outstanding. The play-offs wait by
  name ("Winner of semi-final 1") until both semi-finals are played, then fill
  themselves in.
- **The medals go onto the same scoreboard as the swimming**, so one medal
  tally covers the whole championship. With a single group there is no knockout
  at all — the table decides — and the portal says so rather than inventing
  one.

### The race card

Seeding puts a name in every lane. What happened in that lane is the next thing
anybody writes down — and on a small meet there is no scoring software to
export it from.

So `/results.html` hands the start list back as a card with the swimmers
already on it and one box per lane. Only the mark is typed; the athlete, team,
event, round, heat and lane are already known. Saving it does the three things
that used to happen separately and sometimes not at all: **files the times,
ranks the race** (fastest first, or highest score for the judged sports, with a
dead heat sharing the place and a DNS, DNF or DSQ never getting one), and
**checks every swim against the records on file** before redoing the medal
tally.

A lane left blank is a lane nobody has typed yet, not a swim that did not
happen — clearing one takes the result away rather than filing an empty one.
Typing over a lane corrects it instead of doubling it, and a lane that is not
on the start list is reported rather than silently dropped.

### Accommodation

A regulation prints accommodation as a table, and a price with a description
could not answer the questions a federation actually asks of it:

```
Hotel                     || Room Type || Rates (USD/Night/Person)
Maple Hotel (4*)          || Single    || 150
                          || Twin      || 130
Divalux Resort & Spa (5*) || Single    || 180
                          || Twin      || 150
Room Rates are inclusive of 3 Meals package/day (Breakfast, Lunch, Dinner).
```

So an accommodation line now carries the **hotel and its stars**, the **room
type** (single, twin, double, triple, quad, dormitory — each of which knows how
many it sleeps), **what the rate includes** (room only, bed & breakfast, half
board, full board, or full board and transport), whether the **bus between
hotel, venue and airport** is in it, **how far the pool is**, and any **minimum
stay**. It reads back as one line — "Maple Hotel (4*) · Twin, full board · 130
USD per person / day · transport included · 4.2 km from the venue · minimum 3
nights" — and `/api/competitions/<id>/accommodation` groups it by hotel, which
is how a federation chooses: the hotel first, then the room in it.

### Results, medals and records

`/results.html` is the scoreboard, and the place staff load results from
whatever software the discipline was scored on:

| Discipline | Scored on | Load it as |
|---|---|---|
| Swimming, masters, open water | Hy-Tek Meet Manager, Splash Swim Meet | Lenex `.lef` or `.lxf` |
| Artistic swimming | ISS | CSV export |
| Diving | DiveRecorder | CSV export |
| Water polo | scored by hand | CSV, pasted table, or typed in one at a time |

Hy-Tek's own `.hy3` is a proprietary fixed-offset format and is not parsed:
Meet Manager exports Lenex from **File › Export › Results for Team Manager**,
and that is what the importer asks for — it says so if a `.hy3` is uploaded.

- **Lenex is read properly.** Events, sessions, clubs, athletes, relays,
  results, statuses and the rankings a file carries; zipped `.lxf` files are
  unwrapped first.
- **CSV columns are recognised by their heading** — event, athlete, club,
  place, time, score, round, heat, lane, status, and a good many spellings of
  each. Odd exports can pass a column mapping. Rows that don't fit are
  reported rather than dropped silently.
- **Everything is matched back.** Races onto the programme by code or by
  distance, stroke, gender and relay count; swimmers onto the athletes their
  federation registered, by name and date of birth. What can't be matched is
  kept exactly as it was typed, so a result nobody can match is still a
  result.
- **Races the file didn't rank get ranked** — fastest time, or highest score
  for the judged disciplines — dead heats share a place, and a DNS, DNF or
  DSQ never gets one.
- **Medals come from the deciding round** of each event and age group: the
  final if there was one, otherwise whatever round decided it. The tally
  orders teams by golds, then silvers, then bronzes.
- **Records are flagged automatically.** Put the marks the organisers publish
  on file — world, Asian, championship, meet, national — and any swim that
  goes under one is marked on the scoreboard and listed as a highlight.
- **Recognised and recorded are two different things.** "If the athlete is an
  international participant, the time will not be recognized as a Thailand
  National Record but will be recorded as the Championships Record. […] If any
  member of the relay team is an international athlete, the time will not be
  recognized as a Thailand National Record." So every record on file says who
  it is open to — anyone (a meet or championship record), the record's own
  country (a national record, which is what makes it national), or a named list
  of countries (Asian, SEA). A swim that goes under a record its swimmer is not
  eligible for is **not thrown away**: it is marked as recorded rather than
  recognised, with the reason and where it went instead written on the
  scoreboard, in the CSV, and in the report. For a relay it is checked against
  every swimmer the team entered, because one international member is enough.
  The points table follows: a first place that did not break a *recognised*
  national record scores 18, not 25.
- **A team sees its own.** Their workspace shows their results, their medal
  count and any record they broke, and the scoreboard has an "our team only"
  filter for them.
- **Nothing is public until staff publish it.** Until then only staff see
  results; publishing emails every team contact. Re-importing a corrected
  file replaces that race rather than doubling it, and any import can be
  taken back out again in one click.

## What a customer sees

The portal does two unrelated jobs, and showing everyone both makes both
harder. So after signing in a customer picks what they came for:

| Mode | What it shows |
|---|---|
| Training camp or visit | The price list — pool time, accommodation, meals, transport. |
| Competition entry | A registration code, then entries, rooming, accreditation and results. |

It is a filter on the way in, not a restriction. **Invoices, receipts and the
full order history are common to every mode** — nobody should have to switch
modes to find an invoice — and switching is one click. The choice is
remembered, so they land in the right place next time.

**Exchange rates are staff-only.** A customer quoted 65 USD sees 65 USD;
showing them a rate only invites the question of which rate, on what day, and
their bank will answer differently anyway. The price list, orders and invoices
carry no rate for a customer, and `/api/fx` refuses them outright. The one
exception is a settled receipt, which states the rate the money actually moved
at — that is a record of fact, not an estimate, and they need it for their own
books.

## What it does

- **Orders are baskets.** One order holds many services, each priced from the
  published list: unit price × the quantities it is sold in. A 3-star double
  with breakfast at 65 USD per room/night × 5 rooms × 2 nights is 650 USD, and
  the nights are worked out from the check-in and check-out dates. Transport
  multiplies vehicles × days, meals and gym time multiply people × days, pool
  hire multiplies days. The order total, its currency and its due date all
  follow the lines.
- **The price list is data.** `CATALOGUE_SEED` holds the published codes
  (ACC-01A … FCI-02B) with their units; an administrator re-prices or adds
  services on the *Price list* page. Each line copies the price and wording it
  was sold at, so re-pricing never rewrites an order already quoted.
- **Role-gated accounts.** Customers sign themselves up (individual or
  organisation). Staff and administrator logins come only from
  `POST /api/team`, which administrators can call; an organisation
  administrator can add seats inside their own organisation and nothing else.
- **Polymorphic requests too.** Anything not on the price list is still a
  typed request (hotel, venue, transport, scheduling) with its own
  fields, defined in `SERVICE_TYPES` — no migration to add one.
- **A lifecycle both sides drive.** Staff move an order through the full
  state machine; customers accept or decline their quote and can pull a
  request that hasn't been worked yet. Illegal jumps are refused server-side
  and every change lands in `status_history`.
- **Quote → accept → pay.** A price-list order quotes itself from its lines;
  anything else staff price in one action. The customer is notified, accepts,
  and pays their own balance (a simulated gateway). Payment status is always
  derived from the payment rows, refunds included.
- **Invoice billing for organisations.** Delivered orders for an
  invoice-billed org accrue into a generated monthly invoice, which shows the
  arithmetic behind every line rather than one opaque figure. Invoices are
  single-currency (price-list work is USD, older orders THB), and settling one
  settles its orders, so an order's payment state never disagrees with the
  invoice it was billed on.
- **Vendors, line by line.** Each service on an order can have its own
  supplier and cost — the hotel on the rooms, the van company on the
  transport — so the margin is real and the booking request sent to each
  supplier contains only their lines, with the dates and the rooming list.
  Costs and margins are staff-only and never reach a customer's copy.
- **Find anyone fast.** The staff queue searches travellers' names, passport
  numbers and flight numbers as well as customers and order details, so the
  person who just phoned can be found from what they tell you.
- **A roster per order.** Who is travelling, with passport, nationality,
  dietary and medical notes, emergency contact, and their arrival and
  departure flights. Paste twenty names in at once, then fill in the details.
- **Rooming lists and vehicle manifests.** Each room or van on the order is a
  unit people are placed into, with the capacity from the price list (a double
  sleeps two, a van seats ten). Over-filled rooms, free beds and a headcount
  that doesn't match what was priced are all called out. `/sheet.html?id=N`
  prints the lot — rooming list, airport runs, roster with passports — to hand
  to a hotel or a driver, and both lists export as CSV.
- **Arrivals and departures in time order**, built from the flights on the
  roster, so meeting people at the airport is a list rather than a search
  through an email thread.
- **Payments you can check.** A customer declaring a payment creates a pending
  record with their transfer slip; it counts only once staff match it against
  the bank. Every confirmed payment gets a receipt number and a code anyone
  can check at `/verify.html` without an account. Payments are hash-chained,
  so a row edited behind the app's back is detected and named.
- **Documents to send.** `/document.html?type=quote&id=N` prints a quotation
  or order confirmation on your letterhead, with the line-by-line arithmetic,
  the transfer reference and a validity date; `type=invoice` and
  `type=receipt` do the same for those. Browsers save them as PDF. The
  letterhead comes from `PORTAL_COMPANY_*` settings.
- **Files on an order** — passports, signed quotes, hotel vouchers — stored
  with their SHA-256, typed narrowly (JPG/PNG/WEBP/PDF) and served back with
  nosniff so nothing uploaded can execute.
- **Messages per order,** with staff-only internal notes, replacing the
  email thread that usually lives outside the system.
- **Half-filled forms survive a closed laptop.** A team manager entering twenty
  athletes should not lose the lot to a shut lid. Long forms save what has been
  typed as it is typed, and offer it back on return — "you have an unfinished
  entry from 20 minutes ago: pick it up, or start fresh". A draft belongs to one
  person and nobody else can read it, submitting the form clears it because the
  real row now exists, and anything nobody came back to is swept away after 12
  hours (`PORTAL_DRAFT_TTL_HOURS`).
- **Notifications in the portal and by email.** The bell is always there;
  when SMTP is configured, quotes, status changes, payments, invoices and
  messages also go out by email. Messages are queued to an outbox and sent by
  a background worker, so a slow mail server never slows a page down and a
  refused send is retried rather than lost. Each person can switch email off
  on their account page.
- **A day sheet for staff.** `/today.html` gathers what is actually happening
  across every live order — check-ins and check-outs with room counts,
  transport runs with their route, sessions starting and ending, every
  arrival and departure with flight number and time — grouped by day and
  printable.
- **What arrived, against what was expected.** The figure on a transfer advice
  and the figure that lands in the account are often not the same —
  correspondent bank charges, a rounding, a part payment. `/finance.html` lists
  every payment with both, puts the mismatches first, and lets finance record
  the real number. The claimed figure is kept as the declared amount rather
  than overwritten, so the difference stays visible on the order, the invoice
  and the financial report. Because the payment ledger is hash-chained, a
  correction **re-seals the chain** and writes who changed what, from what, to
  what, into the audit trail: a correction is an event, not an erasure.
- **Reports in CSV, Excel and PDF.** Five of them — athletes and officials
  (with their entries on a second sheet), results and medal tally (with the
  records), financial (invoiced against received, with every payment), and
  accommodation with the rooming list. A federation pulls its own team and
  nothing else; staff pull every team in one file, or narrow to one. Scope
  follows the account rather than a parameter, so there is nothing to get
  wrong.

  Excel and PDF normally mean adding openpyxl and reportlab. Both are written
  here from the standard library instead — `.xlsx` is a zip of XML, and a PDF
  table in a built-in font needs no font embedding — because the dependency
  list being Flask and PyJWT is why this drops onto a server and runs.

  **Every sheet of a report reaches every format.** Excel always put each on its
  own tab; CSV and PDF used to take the first and quietly drop the rest, which
  is a summary lost on most reports and *the allergy list* lost on the caterer's
  sheet. The other sheets follow the first now — in CSV after a blank line and
  the sheet's name, in the PDF on a page of its own. A format that loses data
  without saying so is worse than one that refuses to produce it.
- **Exports for the back office.** Rooming lists and movements per order,
  competition entries and results, and every payment with the rate it went
  through at and the receipt it was issued under, all as CSV.
- **Staff queue** with search, filters, sorting and pagination, plus a
  dashboard: open work, what's due, revenue, margin, outstanding money, team
  load and what needs attention.
- **Roles:** individual, business_user, business_admin, staff, admin. JWT
  auth, PBKDF2 password hashing, stdlib only.

## Layout

`order_portal.py` is the whole application — schema, domain rules, API,
frontend and test suite in one file, in that order. The sections are:

| Section | What's in it |
|---|---|
| Config + schema | env overrides, `SCHEMA_SQL`, `COLUMN_ADDITIONS` |
| Domain logic | service types, status machine, money rules, validation |
| Auth + database | hashing, JWT, request-scoped connections, `ensure_schema` |
| Seed data | the price list, one org, six users, three vendors, an order per lifecycle stage plus a worked price-list order |
| Catalogue | pricing units, the published price list, line-total maths |
| Exchange rates | fetching, caching, the daily updater, conversion |
| Money you can check | receipts, the payment hash chain, the audit trail, login throttling |
| People on an order | the roster, rooming and vehicle plans, flight movements |
| Aquatic sport | the six disciplines, the standard programmes, accreditation categories and access zones |
| Competitions | events, regulation, prices, invitation codes |
| Delegations | a team's registration: people, entries, submission, review and billing |
| Accreditation | card stock sizes, Code 128, issuing and the gate check |
| Results | the Lenex and CSV importers, ranking, medals and records |
| API routes | `/api/*` — auth, team, orders, order items, catalogue, messages, payments, vendors, invoices, notifications, stats |
| Frontend | CSS, shared JS (including the shared line editor), and the ten pages, served as strings |
| Self-test | `--selftest`, the end-to-end suite |

`ensure_schema()` runs on every start: new tables and columns are added to an
existing `portal.db` in place, tables whose CHECK constraints had to grow are
rebuilt around their rows, indexes are created last (so they never reference a
column the database hasn't gained yet), and payments written before the ledger
existed are brought into the hash chain. Upgrading never means `--reset` — the
database from the first version of this file opens in the current one with its
orders, users and payments intact.

Pages: `/` (the public landing page), `/site.html` (where an administrator
edits it), `/live.html` (one championship's public page), `/login.html`, `/orders.html` (customer), `/staff.html` (queue),
`/order.html` (detail), `/dashboard.html`, `/invoices.html`, `/vendors.html`,
`/catalogue.html` (price list), `/team.html` (accounts), `/account.html`,
`/verify.html` (public receipt check), `/sheet.html` (printable operations
sheet), `/document.html` (quote / invoice / receipt), `/today.html` (day
sheet), `/competitions.html` and `/competition.html` (competition setup),
`/join.html` and `/team.html` (a federation's own registration),
`/cards.html` (accreditation design and printing), `/gate.html` (card check),
`/results.html` (results, medal tally and records), `/finance.html`
(reconciliation), `/start.html` (what a customer came for), `/accounts.html`
(user accounts).

### Currency and exchange rates

The price list is published in USD, so price-list orders are priced, quoted and
billed in USD, while customers here transfer THB. Every THB figure therefore
says which rate produced it and when.

- **The day's rate is fetched automatically.** On startup and every
  `PORTAL_FX_REFRESH_HOURS` (default 12) a background thread pulls the current
  rate and caches it in `exchange_rates`, one row per day. Nothing is fetched
  per page — the first lookup of a day would fetch it anyway, the updater just
  means it's already there.
- **A payment stores the rate that applied the day the money moved**, so the
  record never drifts when rates change. Staff can type what the bank actually
  credited in THB, and that figure wins — the stored rate is derived from it
  and marked `bank`, because no reference rate includes a bank's spread.
- **An invoice pins its rate at issue**, so its THB figure never moves.
- **An administrator can set the rate by hand** on the Price list page (the
  rate your bank quoted, say); a manual rate beats the fetched one for that day.
- **If the source can't be reached**, the most recent cached rate is used and
  flagged (shown with a `*`), falling back to `PORTAL_USD_THB` only when there
  is no cached rate at all. A failed fetch backs off for five minutes rather
  than slowing every page.

| Setting | Default | What it does |
|---|---|---|
| `PORTAL_FX_PROVIDER` | `frankfurter` | Rate source: `frankfurter` (ECB reference rates), `erapi`, or `none` to disable fetching |
| `PORTAL_FX_URL` | — | A URL template of your own, e.g. your bank's feed: `https://…/{date}?from={base}&to={quote}`; must return `{"rates": {"THB": 32.7}}` |
| `PORTAL_FX_REFRESH_HOURS` | `12` | How often the background updater pulls a rate |
| `PORTAL_FX_SPREAD` | `0` | Percent added to the reference rate, if you want estimates to land nearer what the bank charges |
| `PORTAL_FX_TIMEOUT` | `6` | Seconds to wait on the rate source |
| `PORTAL_USD_THB` | `36.0` | Last-resort rate when there is no live or cached one |

Email (all optional — without `PORTAL_SMTP_HOST` nothing is queued and the
portal stays in-app only): `PORTAL_SMTP_HOST`, `PORTAL_SMTP_PORT` (587),
`PORTAL_SMTP_USER`, `PORTAL_SMTP_PASSWORD`, `PORTAL_SMTP_FROM`,
`PORTAL_SMTP_TLS` (STARTTLS, on by default), `PORTAL_EMAIL_INTERVAL`,
`PORTAL_EMAIL_ATTEMPTS`, and `PORTAL_BASE_URL` so links in emails point
somewhere. `--no-email` starts the server without the sending worker.

Letterhead for documents: `PORTAL_COMPANY_NAME`, `PORTAL_COMPANY_ADDRESS`,
`PORTAL_COMPANY_EMAIL`, `PORTAL_COMPANY_PHONE`, `PORTAL_COMPANY_TAX_ID`,
`PORTAL_COMPANY_BANK` (bank details printed on quotes and invoices), and
`PORTAL_QUOTE_VALIDITY_DAYS`. Payments: `PORTAL_PAYMENT_WEBHOOK_SECRET`
enables the gateway callback; `PORTAL_LOGIN_ATTEMPTS` and
`PORTAL_LOGIN_WINDOW` tune sign-in throttling.

`--no-fx` starts the server without the background updater. Older
single-service orders remain priced in THB and are unaffected.

### `work-order-portal/`

The original multi-file version of the same app (`app.py`, `routes/`,
`static/`, …), kept as a reference for how this splits into modules. It has
**not** been updated with the features above — `order_portal.py` is the
current one.

## The translation service, and why the word is still in the schema

The portal began as an order system for translation work, and for a while it
took both: documents to translate alongside rooms, vans and pool time. The
translation side has been retired. Nothing offers it — it is gone from
`SERVICE_TYPES`, from the customer modes, from the order form and from the
navigation — and `POST /api/orders` answers `Unknown service_type` to anyone
who asks for it by hand.

One place still names it. The `orders` table's CHECK constraint keeps
`'translation'` in its list, and that is deliberate: `rebuild_table()` recreates
that table around the rows a database already holds, and a portal that took
translation work for two years must not lose two years of orders, payments,
invoices and message threads to a constraint. Those rows still list, still open,
still carry their attributes, and still count in the revenue report under a
`translation` heading. They simply cannot be joined by new ones.

If you are starting from `--empty` this never arises, and the constraint is
three words of history in a file that has plenty of it.

## Running it on a Windows machine

`packaging/` turns this file into an installer that makes a Windows computer
the machine the rest of a venue talks to. Nobody needs a Windows machine to
build it: `.github/workflows/windows-installer.yml` builds on GitHub's own
Windows runner on every push, and the result is on the run's Artifacts page.
Push a tag like `v1.0.0` and it is attached to a Release as well.

| File | What it is |
|---|---|
| `packaging/calms.spec` | PyInstaller: one file in, `dist/calms.exe` out |
| `packaging/calms.iss` | Inno Setup: the wizard, the service, the firewall rule |
| `packaging/README-TH.md` | The Thai guide for whoever installs it at the venue |
| `packaging/requirements-build.txt` | What a build machine needs |

Three things change when this runs frozen rather than from source, all of them
in `installation_dir()`, `signing_key()` and `load_settings_file()`:

**Where the data goes.** From source, beside this file. Frozen, in
`C:\ProgramData\CALMS`, because PyInstaller unpacks itself into a temporary
folder that Windows deletes on exit — a database written beside the executable
is gone the moment somebody closes the program.

**Where the signing key comes from.** `PORTAL_SECRET_KEY` still wins. Without
it, a packaged build mints one on first run and keeps it beside the database,
so no two installations share a key and tokens survive a restart. From source,
the development key, with the warning it has always printed.

**Where the settings come from.** A Windows service has no shell to export
environment variables in, so an installed copy reads `KEY=VALUE` lines from
`calms.env` beside its database. Anything already in the real environment wins
over the file, and a command-line flag wins over both.

The installer registers a Scheduled Task rather than a Windows service, which
avoids bundling a service wrapper and keeps the download to one file. It opens
the port only when asked to be reachable, and the uninstaller takes the task
and the firewall rule away again.

**The wizard is the only part of this most people see.** It is drawn in the
system's own teal — the setup file, the panel beside Welcome and Finished, and
the mark in the corner of every other page all come out of
`packaging/make_icon.py`, from the same rounded square and waves as the program
icon, as BMP because that is what Inno Setup reads. Modern wizard style had
quietly dropped the welcome page, which is the one place that says this
computer becomes the server everyone else depends on; it is shown again, saying
that. The port sits beside the access question rather than on a page of its
own, being the other half of the same question. The installing page says what
it is doing rather than listing filenames.

**What it does besides copying files.** A scheduled task to start on boot, the
firewall rule, a signing key minted for this installation, the administrator,
and a nightly backup at 03:00 — each run into its own dated folder, the most
recent thirty kept, quiet when the scheduler runs it and interactive when a
person does. When the answer was anything but *this computer only* it also
holds the power settings open, because a server that falls asleep takes the
venue with it; a machine only serving itself keeps its battery.

**Stopping it is not ending the task.** A PyInstaller onefile build unpacks
itself and then re-runs the *same* path as a second process, so `calms.exe` is
open twice over. `schtasks /End` takes the first and leaves the second holding
the file, which Windows then refuses to replace — *DeleteFile failed; code 5*,
on an upgrade, after the wizard has finished asking its questions. Every place
that means to stop the program now kills the tree by name as well: the
installer, the uninstaller, and *Stop the service*. The installer proves it
worked by deleting the file rather than assuming, and if something still holds
it — a console somebody started it in, an antivirus mid-scan — it falls back on
the one move Windows does allow, renaming a running image out of the way, so
the new build has somewhere to land.

**Installing over the top is the upgrade path.** The installer knows it is one
because the data folder already holds a database, and then it stops the service
before replacing files (Windows will not overwrite a running executable), asks
only for the folder and for who may reach it, leaves `calms.env` alone so a
hand-typed mail password survives, and never touches the database — `--setup` migrates in place
and refuses to wipe. The task runs the executable with `--home`, so the
settings file beside the database is the single source of truth for host and
port rather than a command line that would silently outrank it.

**Changing who can reach it, afterwards.** Three things have to agree: the
`PORTAL_HOST` line in `calms.env`, the firewall rule, and a restart. Done by
hand at a venue that is three chances to do two of them, so it is one command.
`--access local|network|internet` writes the settings half, leaving every other
line of the file — a mail password included — where it was, and says out loud
what the operating system still has to do; the installer writes an `access.cmd`
that runs it and then does the firewall and the restart, reached from the Start
menu as *Who can reach this*. It reads the port back out of `calms.env` rather
than assuming 5000, so a rule is never opened on a port nothing answers on.
Installing over the top asks the same question, opened on the current answer,
and applies it through the same command — because `calms.env` is deliberately
left alone on an upgrade, rewriting the file is not available.

**Behind a tunnel, every request arrives from this machine.** cloudflared
connects to `localhost`, so `remote_addr` is always `127.0.0.1` and the caller's
real address can only come out of a header. A browser on the venue's own
network arrives directly, and there its header is only a claim. `client_ip()`
believes a forwarded header *only* when the connection itself came from
localhost — which behind the tunnel means cloudflared and nothing else —
preferring Cloudflare's `CF-Connecting-IP` and otherwise reading
`X-Forwarded-For` from the end, where the nearest proxy appends, rather than
the start, which the client writes. Taking the header as sent, which is what
the code did, let anything on the network invent an address per request and so
collect a fresh per-address throttle allowance each time — the limit that stops
somebody walking a list of email addresses; the per-account limit was never
affected — and wrote whatever it liked into the audit log.

**The finish page offers only an address that answers.** Choosing *also from
outside* and typing a name used to put that name up as the address other
computers open. Nothing is listening there: this installer does not build the
Cloudflare Tunnel, and the name only reaches `calms.env` so that links in email
point somewhere sensible once one exists. Somebody followed that screen and
found nothing. The last page now shows the network address, which works today,
and says separately that the public name does not answer yet and what is
missing; the option and the hostname page say the same in their own words.

**The name it answers to is a separate question from who may reach it**, and
it arrives later: choosing to be reachable from outside is a decision somebody
makes at install time, while the hostname comes from whoever set the tunnel up,
often the next day. `--base-url` writes `PORTAL_BASE_URL` the same careful way
`--access` writes `PORTAL_HOST` — one line, the rest of the file untouched —
normalising a bare `calms.example.org` into an address and refusing anything
that is not one. It matters more than it looks: every link in every email the
system sends is built from it, so until it is set those links point at a
machine nobody outside the building can see. The hostname page is now shown on
an upgrade too, pre-filled, rather than skipped — letting somebody choose
"also from outside" and then never asking what it is called leaves the choice
half made — and the Start menu's *Who can reach this* asks for it as well.

Two things it cannot fix. An unsigned installer makes Windows show
*Windows protected your PC*, and buying a certificate is not the cure it is
usually taken for: Microsoft's own guidance is that EV certificates no longer
affect SmartScreen behaviour, and an ordinary one only helps once publisher
reputation has accumulated across downloads this will never have. Right-click,
Properties, Unblock clears the mark-of-the-web and skips the prompt for free;
a self-signed certificate trusted on the venue's own machines clears it there
properly. Neither does anything for a stranger's computer, which is the point
of the warning.
And a LAN install speaks plain HTTP: passwords and passport numbers cross the
venue's wifi unencrypted unless the Cloudflare Tunnel option is used, which is
also the only way anybody outside the building can reach it. The installer does
not set that tunnel up: choosing the third option binds the same address the
network option does, and installing `cloudflared`, pointing it at
`http://localhost:5000` and setting `PORTAL_BASE_URL` are still three manual
steps. Until they are done the third option and the second behave identically,
and both the manual and `--access internet` say so.

## Running it on a cloud

The same file runs in a container, and `Dockerfile` plus `railway.json` are
all Railway (or any host that runs one) needs. Three things change when the
machine is not in the building, and each is handled in the code rather than
by a wrapper script:

**What an installed copy starts with.** A container starts with nothing but
`python order_portal.py`, and the first time one did, CI caught it seeding the
demo accounts — a system on the internet with `admin123` on it. An installed
copy (packaged, or told where to live) that serves an empty database now gets
exactly what the installer gives it: the schema and one administrator from
`PORTAL_ADMIN_EMAIL` / `PORTAL_ADMIN_PASSWORD`. Demo data is for a checkout run
in place, where it always was.

**Where things live.** `PORTAL_HOME=/data` puts the database, settings file,
signing key and backups on the volume, which is the only thing that survives
a redeploy. A copy told where to live — by `--home` or `PORTAL_HOME`, not only
a frozen build — now mints a signing key of its own and keeps it there, so
tokens survive a restart without anybody setting `PORTAL_SECRET_KEY`. A plain
checkout still gets the development key and the warning.

**Backups with nobody to schedule them.** `--backup` snapshots the database
through SQLite's own backup API into a dated, gzipped folder and keeps the
newest thirty; the server takes one itself every night at 03:00 local
(`PORTAL_BACKUP_HOUR`, `PORTAL_BACKUP=off`). Windows still has its scheduled
task; everywhere else, this.

**What goes over the wire.** JSON answers above a kilobyte are gzipped and
carry an ETag, so a scoreboard polling from two hundred phones gets a 304 and
no body while nothing has changed. The pages already did this; the API, which
is what repeats, did not. Measured against a seeded championship: 136 MB
resident, two CPU-seconds for three hundred requests, a database under a
megabyte — about two dollars a month of Railway's five.

`.github/workflows/container.yml` builds the image on every push and proves it
serves: health answers, the database and key land on the volume and not in the
image, both survive a restart, and JSON comes back compressed and then as 304.
The Thai manual is `packaging/README-RAILWAY-TH.md`.

## Not yet built


- A bank feed: the fetched rate is a mid-market reference rate, which is never
  exactly what a bank gives. Point `PORTAL_FX_URL` at your bank if it publishes
  one, set `PORTAL_FX_SPREAD`, or have staff record the credited THB amount.
- SMS delivery (email is in; `notify()` is still the one place another
  channel would hook in).
- A real payment gateway: `POST /api/orders/:id/pay` simulates a successful
  charge rather than redirecting and waiting on a webhook.

## Testing

`python3 order_portal.py --selftest` spins the API up against a throwaway
database and runs 1,313 checks: signup for both account types (and that signup
can't grant itself a staff role), who may create which accounts, per-role
visibility, the order lifecycle from both sides, the price list and the
line-item arithmetic, quoting, payments and refunds, messages and internal
notes, vendors, invoice generation and settlement, notifications, stats, every
page rendering, rosters and rooming, payment verification and receipts,
tamper detection on the payment ledger, the signed gateway webhook, upload
type rejection, login throttling, exchange rates (including the HTTP fetch
itself, against a local stand-in source, and what happens when that source is
unreachable), competitions end to end — programme, prices, reference codes, a
federation registering, entries, accreditation cards and the gate — results
imported from a Lenex file and from CSV (including the ranking, the medal
tally, record flagging, replacing a re-imported race and undoing an import),
invoicing a team for a competition and the receipt that follows,
and the schema upgrade path — including rebuilding an older `orders` table in
place. The meet-day half is covered too: seeding heats and lanes in all three
styles, the foreign-swimmer cap on a final, filing a race card and the ranking
that follows it, withdrawals and their fees, protests and their deposits, the
judging obligation and the charge for missing it, the timetable and the
deadlines that hang off it, relay squads and the legs they swim, dive sheets
and the judges' panels that score them, coach cards and the difficulty they
declare, medal ceremonies and the podium the
minus one rule leaves, open water from the course to the classification, the
record book and what a meet does to it, the public scoreboard and what it must
not leak, the duty roster and the clashes it refuses to write down, the
transport plan and the runs it groups flights into, the visa checks and the
invitation letters that follow them, the caterer's headcount and the dietary
text it reads, the qualifying standards and what a time in the wrong pool can
and cannot prove, the training pools and the lanes they will and will not
hold, the Thai translations and what a PDF does with them, and the
certificates. It makes no network calls.
Run it after any change in here.

One of those checks reads this file's own source rather than calling it, and
looks for the mistakes that have actually been made in here and that nothing
else catches: a dict literal with the same key twice (`COLUMN_ADDITIONS` once
had two `"orders"` entries, and the second silently shadowed the first, so
three columns were never added to existing databases), two routes registered on
the same method and path (Flask keeps the first and the second quietly never
runs), a column listed in `COLUMN_ADDITIONS` that is not in the `CREATE TABLE`
(a fresh database and an upgraded one then end up different shapes), an index
naming a column that does not exist, and a function nothing calls — a helper
replaced rather than removed reads as live code to whoever comes next. None of
them fail at import. All of them fail in production. The suite also hands the
checker a scrap of source with one of each planted in it, because a check that
never fires is indistinguishable from one that is broken.

### Speed

Measured against a full championship — 30 federations, 750 people, 1,064
entries, 118 events, the whole meet seeded into 96 start lists and then raced:

| | |
|---|---|
| Any competition, team or programme read | 2–7 ms |
| Entries CSV, athletes report (CSV/Excel) | 12–27 ms |
| Seeding every event in the meet | under 100 ms |
| The whole meet's start lists (367 KB of JSON) | 18 ms |
| Filing a race card — times, ranking, records, medal tally | 11 ms |
| Racing all 96 events, card by card | 1.6 s |
| Planning a medal ceremony for every decided event (95 of them) | 20 ms |
| The whole ceremony running order, with every podium | 13 ms |
| Changing the podium rule, which redoes every medal in the meet | 16 ms |
| 60 dive sheets (360 dives) read back | 7 ms |
| Scoring one dive — strike, multiply, re-place the event | 5 ms |
| Any of the nineteen reports, in any of the three formats | 3–54 ms |
| 750 flights grouped into 43 vehicle runs | 28 ms |
| The whole transport plan read back (43 runs, 750 flights) | 16 ms |
| 750 passports checked against the visa routes | 22 ms |
| The caterer's headcount — 750 eaters, 12 days, three services | 38 ms |
| One federation's invitation letter, delegates and all | 4 ms |
| A 750-page PDF of certificates | 29 ms |

Pages are built once at import, so each is gzipped once and given an ETag: the
heaviest page is 183 KB of HTML and 41 KB over the wire, and a second visit is
a 304 with no body at all.

SQLite on one file, and nothing in the read paths grows worse than linearly
with the number of teams.
