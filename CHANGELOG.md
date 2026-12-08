# Changelog

How this portal grew, from the single file that was uploaded to what is here
now. Newest first. Every entry is one commit on
`claude/gifted-lovelace-h995jw`, and the check count is the self-test suite
(`python3 order_portal.py --selftest`) at that point.

The file started at **1,230 lines** and is now **45,259**. The dependency list
has not changed: Flask and PyJWT.

---

## Where it started — 1,230 lines, no tests

The uploaded `order_portal.py` was a working single-file Flask + SQLite portal:
customers could raise an order, staff could see a queue and move it through a
status machine, with JWT login, PBKDF2 password hashing and a small HTML
frontend served as inlined strings. Orders were one service each, prices were
typed in by hand, and there was no test suite.

Everything below keeps that shape — one file, no build step, stdlib plus Flask
and PyJWT — because that is what makes it deployable.

---

## Competitions, in depth

### The administrator dresses the whole system
The front page could carry a banner photograph and a colour, but every page
behind sign-in looked the same everywhere. Settings → Front page now has a
"Look of the system" card: a logo that sits in the top bar (and becomes the
browser tab icon), a background picture shown faintly behind the staff and
team pages, a main colour for buttons, links and active tabs, and a colour for
the top bar itself, with the writing on it turned white or dark to suit. It
all arrives through a small `/theme.css` that every page links after its own
styles, because the pages themselves are built once and served compressed.
Clearing a colour or removing a picture puts the shipped look back.

### Long menus fold into drop-downs
Staff saw eleven links across the top bar, and a competition had nineteen tabs
in one row: too many to find anything in. The top bar now keeps Queue and Today
as links and puts the rest under Competitions, Money and (for an admin)
Settings, each opening a menu. A competition's tabs sit under four headings:
Set-up, Teams & entries, Running the meet and Logistics. A heading shows which
of its tabs is open. Escape or a click elsewhere closes a menu. The new
headings have Thai translations.

### Two backups in one second no longer share a folder
Backup folders are named to the second, so a second backup in the same second
wrote into the first one's folder. The self-test takes three in a row and
caught it on `main`. A backup whose folder already exists now gets the next
free name (`…_120000-02`, `-03`), which still sorts by age for the pruning.

### Railway builds again: no VOLUME in the Dockerfile
Railway refuses to build a Dockerfile that declares `VOLUME`, so the first
deploy of CALMS failed validation and the old portal stayed up. The line is
gone; the volume is attached at `/data` in the service settings, as the guide
already said. The self-test now checks that `/data` is the home and that the
Dockerfile declares no `VOLUME`. Railway mounts a volume as root and the image
runs as an ordinary user, so the Thai guide adds `RAILWAY_RUN_UID=0` to the
variables to set.

### Licensed under the GNU AGPL, version 3
The repository gains a `LICENSE` with the full text of the GNU Affero General
Public License, version 3, copyright TransCOMLS, and the program says so in an
SPDX line at the top. The AGPL rather than a looser licence because CALMS is a
web application: anybody may run and change it, but whoever offers a changed
copy to other people over the network has to give them its source as well.

### Cloud only: the Windows installer is retired
CALMS now runs on the cloud and nowhere else, so the Windows installer is gone:
the Inno Setup script, the PyInstaller spec, the wizard artwork and the script
that drew it, the build requirements, the venue guide and the workflow that
built `CALMS-Setup.exe` on a Windows runner. The self-test checks that read the
installer script went with it.

The self-test used to run only inside that workflow, so it now has a job of its
own in `.github/workflows/container.yml`, beside the image build. The README's
Windows section is gone, and the Thai Railway guide no longer weighs a venue
machine against the cloud; it says plainly that the system needs the internet
and that a backup connection at the venue is worth having.

### The same file, in a container — 1,313 checks
The decision to move off the venue machine and onto Railway. Nothing is
rewritten: the program is Python and SQLite, and a container is a Linux box,
so what changes is the handful of things that assumed a desk to sit on.

A copy told where to live — `--home` or `PORTAL_HOME`, which is what a
container sets — now mints its own signing key and keeps it beside the
database, the way a frozen build already did. Before, only a frozen build got
one; a container ran on the development key with a warning nobody reads in a
log. The port a platform hands out in `PORT` is honoured, with ours still
winning.

Backups, which Windows left to a scheduled task, are now in the program:
`--backup` snapshots the database through SQLite's backup API into a dated,
gzipped folder and keeps the newest thirty, and the server takes one itself
every night at 03:00 local. The manual is blunt that a Railway volume has no
copy anywhere else, and says how to pull one out before every event.

JSON answers above a kilobyte go out gzipped with an ETag, so the one piece of
traffic that repeats — the scoreboard on every phone in the stands — costs a
304 and no body while nothing has changed. The pages already did this; the
API did not. Measured first against a seeded championship: 136 MB resident,
two CPU-seconds for three hundred requests, a database under a megabyte.
About two dollars a month of the five the plan includes, which made the
exercise one of not falling over rather than of saving money — hence the
health check in `railway.json`, a single replica because SQLite is one file,
and the advice to deploy from a `release` branch so a push does not restart
the system in front of a referee.

The first run of that CI job earned its keep at once: the container had
started with nothing but `python order_portal.py`, and that path seeded the
demo accounts — a system on the internet with `admin123` on it. An installed
copy serving an empty database now gets what the installer gives it, the
schema and one administrator from the environment, and a check starts a copy
that way and reads the users table: one row, the one it was given.

A `Dockerfile` that runs as its own user with nothing baked in, a CI job that
builds it and proves it serves, keeps its data across a restart and compresses
what it sends, and eighteen checks on the parts that can be run without Docker.

1,313 checks.

---

### What a request says about itself — 1,295 checks
Putting the system behind a Cloudflare Tunnel changes who every request
appears to come from. cloudflared connects to `localhost`, so `remote_addr`
becomes `127.0.0.1` for everybody and the caller's real address can only come
out of a header. Four places needed that address — the audit log, the login
throttle, the password-reset throttle, and the row written when a reset token
is issued — and all four read `X-Forwarded-For` exactly as sent.

A browser on the venue's own network does not go through any proxy. Its header
is a claim, and believing it meant anything on that network could write a new
address on every request and collect a fresh per-address allowance each time.
That is the limit that stops somebody walking a list of email addresses; the
per-account limit of eight was never affected, which is why this is a hole
rather than an open door. The audit log was being written from the same header
and would have recorded whatever was put in it.

`client_ip()` now believes a forwarded header only when the connection itself
came from localhost, which behind the tunnel means cloudflared and nothing
else. It prefers Cloudflare's `CF-Connecting-IP`, and otherwise reads
`X-Forwarded-For` from the end — where the nearest proxy appends what it
actually saw — rather than the start, which the client writes.

Found while writing the tunnel instructions rather than from a report, which
is the good way round. The manual now carries those instructions in full:
which program to install (the desktop Cloudflare One app is WARP and is the
wrong direction entirely), that the public hostname's service type must be
HTTP and not HTTPS or it answers 502, that the name typed into the installer
only fixes links in email and is not what makes the domain work, and to test
from a phone on mobile data because a test from the venue's own network cannot
tell the tunnel from a direct connection.

Four checks, two of which go red when the header is trusted as it used to be.

1,295 checks.

---

### The wizard, drawn before it was built — 1,291 checks
The installer was drawn on paper before it existed, and the built one had
drifted from the drawing. This closes the gap, and the sharpest thing it
closes is not visual.

Choosing *also from outside* and typing a name put that name on the finish
page as the address other computers open. Nothing answers there. This
installer does not build the Cloudflare Tunnel; the name only reaches
`calms.env` so that links in email point somewhere sensible once a tunnel
exists. Somebody read that screen, typed the name, and found nothing — which
is exactly what the screen deserved. The last page now shows the address that
works today and says separately that the public name does not answer yet and
what is missing. The option and the hostname page say the same in their own
words, and the hostname page no longer opens with reassurance about
certificates before it has admitted that nothing is listening.

Design. The setup file, the panel beside Welcome and Finished, and the mark in
the corner of every other page are drawn by `make_icon.py` in the system's own
teal, from the same rounded square and waves as the program icon, written as
BMP because that is what Inno Setup reads. Modern wizard style had quietly
dropped the welcome page — the one place that says this computer becomes the
server everyone else depends on — so it is shown again, saying that. The port
moved onto the access page, being the other half of how other computers reach
this one; a page asking a single number is a page people click past. The
installing page says what it is doing instead of listing filenames, and the
last page offers to open the system.

Function the drawing promised and the build did not have: a nightly backup at
03:00, because a backup nobody remembers to take is not one; and the power
settings held open when the machine is serving others, because a server that
falls asleep takes the venue with it — not when it is only serving itself, so
a laptop keeps its battery.

`backup.cmd` worked out a timestamp and then never used it. Every run copied
over the same three files, so taking a second backup destroyed the first: one
backup, forever, pretending to be a series. Each run now gets its own dated
folder and the most recent thirty are kept. The nightly run also had to stop
using `pause` — as SYSTEM at 03:00 nobody is there to press it, and it would
have backed up once and then sat waiting until the machine was rebooted.

Eight more checks, on the things that cannot be seen from here: the artwork is
named and exists, the welcome page is not skipped, the port is asked beside
the access question, a backup lands in a folder of its own, the nightly run is
quiet and daily at 03:00, its task is removed at uninstall, and no address
needing an unbuilt tunnel is offered as though it worked.

1,291 checks.

---

### The box for the domain name that never appeared — 1,283 checks
"Why is there no field to type the domain when I pick the third option?"
Because on an upgrade the hostname page was skipped outright, along with the
port and the administrator. Skipping those is right. Skipping this one was
not: the access page had just been changed to be asked every time, so somebody
could now choose *also from outside* on an upgrade and never be asked what the
system is called. A choice half made is worse than one not offered.

The hostname page now follows the same rule on an upgrade as on a first
install — shown when, and only when, the third option is chosen — and it opens
pre-filled with the name already in `calms.env`, with the scheme stripped
because the box asks for a name rather than a URL.

Applying it needed the same route the access answer needed, since an upgrade
leaves `calms.env` alone on purpose: `--base-url` writes that one line and
nothing else, turning a bare `calms.example.org` into an address and refusing
anything that is not one. It is a separate command from `--access` because the
two arrive at different times — the decision at install, the name from whoever
set the tunnel up, often a day later. The Start menu's *Who can reach this*
asks for it too, after the third option, with blank meaning keep what is there.

This is not cosmetic. Every link in every email the system sends is built from
`PORTAL_BASE_URL`; until it is right they point at a machine nobody outside
the venue can reach.

Eight checks, three of them against the installer script. One of those first
passed with its fix removed — `--base-url` appeared elsewhere in the file —
which is the second time that trap has been walked into in two commits, so it
now reads only the block that applies the setting.

1,283 checks.

---

### Ending the task was not stopping the program — 1,275 checks
An upgrade stopped dead on a dialog nobody wants to see halfway through an
install:

```
C:\Program Files\CALMS\calms.exe
An error occurred while trying to replace the existing file:
DeleteFile failed; code 5.  Access is denied.
```

The installer did stop the scheduled task first, which was supposed to be the
whole answer and had been written down as such. It was not. A PyInstaller
onefile build unpacks itself to a temporary folder and then re-runs the *same*
path as a second process, so `calms.exe` is open twice over; `schtasks /End`
takes the first and leaves the second holding the file. Windows will not
replace a running image, so the copy step failed — and it failed *after* the
wizard had asked everything, which is the worst place to fail.

Three places meant to stop the program and all three had the same gap: the
installer, the uninstaller, and *Stop the service* in the Start menu. That
last one is the sharpest, because it is what the manual tells somebody to use
before an upgrade, and it was leaving the program running. All three now kill
the tree by name as well as ending the task.

The installer no longer takes its own word for it either: it deletes the file
to prove it is free, retrying for six seconds, and if something still holds it
— a console somebody started it in, an antivirus mid-scan — it falls back on
the one move Windows does allow, renaming a running image out of the way so
the new build has somewhere to land. The leftover is swept up on the next
install and at uninstall. Only if even that fails does `PrepareToInstall`
return, which gets a sentence somebody can act on instead of a Win32 error
code, and stops before a single file has been touched.

Four checks, each put to the test by removing the fix it describes: the
installer, the uninstaller and the service script each kill the program rather
than just the task, and a build that had to be renamed is cleaned up.

1,275 checks.

---

### Choosing again who can reach it — 1,271 checks
"If I install the update over the top, can I pick a different answer to *who
can reach this*?" No — and finding out why turned up two worse things.

The installer skipped that page entirely on an upgrade, on the reasoning that
an upgrade should change nothing it was not asked to. Which is right about the
port, the hostname and the administrator, and wrong about this one: who is
allowed to connect is the answer that differs between a rehearsal in an office
and the championship itself. The page is now asked every time, opened on the
setting currently in `calms.env` so passing straight through it changes
nothing.

Applying it needed a different route, because an upgrade deliberately leaves
`calms.env` alone to protect a hand-typed mail password, so the file cannot
simply be rewritten. `--access local|network|internet` changes that one line
and nothing else — verified against a file holding a comment and
`PORTAL_SMTP_PASSWORD`, both still there afterwards — and prints what the
operating system still has to do. The installer now calls it, and so does a
new `access.cmd` behind a Start menu entry, *Who can reach this*: a numbered
menu that does all three parts, the settings line, the firewall rule and the
restart. Three chores by hand at a venue is three chances to do two of them.
It reads the port back out of `calms.env` instead of assuming 5000, so the
rule is never opened on a port nothing is listening on.

The two worse things were both the same mistake. `IsUpgrade` asks whether the
database exists — and `--setup`, which runs during the install step, creates
it. Everything that asked after that point got "yes" on a brand-new install.
So the finish page congratulated a first-time installer on an *update* that
had "left your data exactly as it was", never showing them the address or the
account they had just created; and the firewall rule, guarded by
`not IsUpgrade`, was never added at all — the network option, the one the
manual tells people to choose, opened no port on any install ever made. The
answer is now captured once, before `--setup` runs. The firewall rule is also
cleared on every install and re-added only if asked, because narrowing the
access on an upgrade has to close the port again or the change is a lie.

Seven checks hold the installer script to this, since none of it can be run
anywhere but Windows: that nothing after the install step asks whether this
was an upgrade, that the firewall is cleared unconditionally, that the access
page is not skipped, that the answer is applied when the settings file is
kept, that the shortcut is written and removed again, that the Pascal
balances, and that no line ends in a backslash — Inno has no line
continuation, and a stray one silently truncates. Each was put to the test by
reintroducing the bug it describes and watching it go red.

Also written down plainly, in both the manual and the README: the installer
does not set up the Cloudflare Tunnel. The third option binds what the second
binds, and until `cloudflared` is installed and `PORTAL_BASE_URL` is set, the
two behave identically. `--access internet` says the same thing to anyone who
runs it.

1,271 checks.

---

### Installing over the top — 1,257 checks
"Can I just run the new installer over the old one?" is the right question to
ask before trusting software with a championship, and the honest answer was
four things long.

The service would still be running `calms.exe`, and Windows does not let an
installer overwrite a running executable. The installer now stops the
scheduled task before a single file is copied, and starts it again afterwards.

`calms.env` was rewritten every time, so a mail password somebody had typed in
by hand would have gone on the first upgrade. It is left alone when it exists.

The administrator page was always shown, and `--setup` correctly refuses to
touch an account that already exists — so somebody would have typed a new
password, been told nothing, and believed they had changed it. An upgrade now
asks nothing but the data folder: the port, the access scope and the account
are all already settled.

And the fourth, which only bit if somebody moved the data: the application
always looked for its settings in `%PROGRAMDATA%\CALMS`, whatever folder the
installer had been pointed at, so a settings file written anywhere else was
silently ignored. There is a `--home` now, and the scheduled task passes it.
That also removed a disagreement nobody would have enjoyed debugging: the task
used to pass `--host` and `--port` on the command line, which outranks the
settings file, so editing `calms.env` to change the port would have appeared
to do nothing.

An upgrade is not guessed at — it is "this data folder already has a database
in it", which is exactly the condition that matters.

### The installer hung, and what it was about to do was worse — 1,255 checks
The first real install stopped on *Installing* and stayed there. The installer
ran `calms.exe --empty` and waited for it, and `--empty` does not come back:
it prepares a database and then starts serving, which is exactly right at a
desk and a hang inside an installer. The evidence had been in front of me for
days — every local run of `--empty` had to be killed by a timeout.

Underneath it was the worse bug. `--empty` means *start over*, so it calls
`init_db(reset=True)`, which deletes the database file. The installer called
it on every install, so running the installer again to upgrade would have
deleted the championship — silently, at the moment somebody thought they were
being careful by updating. Nobody would have found that until it had already
happened.

`--setup` is the command an installer should have had: it brings the schema up
to date, creates an administrator only when there is nobody at all, never
wipes, and exits. The installer calls that now.

Five checks hold it there, and they are the kind worth having. One runs
`--setup` under a timeout and fails if it does not come back, because "it
hangs" is not something a return code tells you. The others put a championship
into the database, run `--setup` again the way an upgrade would, and assert the
championship is still there. Making `--setup` destructive on purpose turns two
of them red; that is what the suite is for.

### Thai in a console that cannot carry it — 1,250 checks
The first build on the Windows runner went red, and what it caught was worth
the trip. Windows hands a program the machine's legacy code page rather than
UTF-8, and cp1252 has no Thai character in it at all. So `--i18n-import`,
which prints each line it changed, died on its first Thai line:

    UnicodeEncodeError: 'charmap' codec can't encode characters in
    position 17-22: character maps to <undefined>

Nothing was wrong with the packaging. This was the application, on the one
platform it is being packaged for, in the command whose whole job is to carry
somebody's Thai corrections back into the system. It had never shown up here
because this machine's console is UTF-8 and always has been.

`use_utf8_console()` now states the encoding on stdout and stderr rather than
inheriting one that cannot hold the text, with `replace` as the backstop so a
console whose font lacks a glyph draws a box instead of stopping the program.

The more useful half is that the suite now proves it on any machine. The three
subprocesses that exercise `--i18n-import` are handed `PYTHONIOENCODING=cp1252`
— the console Windows would have given them — so the bug is now reproducible
on Linux. Taking the fix out makes four checks go red, including the file's own
structure check noticing the function is defined and never called; putting it
back makes them green. The parent reads the child's output tolerantly too, so a
child that does get this wrong fails its own check instead of ending the suite
with a decode error from the harness, which is what happened the first time.

### An installer, and the three things that break when you freeze a script — 1,250 checks
This now builds into `CALMS-Setup-<version>.exe`: a Windows machine runs the
installer, answers five questions, and becomes the server the rest of the
venue talks to. The build happens on GitHub's Windows runner, because
PyInstaller cannot cross-compile and nobody should need a Windows machine of
their own to make one.

Being one file with every page inlined as a string turned out to be the thing
that made this easy — there is no templates folder and no static tree to
collect, so the PyInstaller spec has no `datas` at all. What was not easy was
what a frozen script gets wrong:

**It writes its database into a folder Windows deletes.** `BASE_DIR` was
`Path(__file__).parent`, which under PyInstaller is the temporary folder the
bootloader unpacks into and removes on exit. A championship would have
survived exactly until somebody closed the program. Frozen builds now keep
their data in ProgramData, and the CI step that starts the packaged executable
asserts the database landed where it was told, because this is not a bug you
notice by looking.

**It has no shell to be configured from.** A service started by the task
scheduler inherits nothing, so an installed copy reads `KEY=VALUE` lines from
`calms.env` beside its database — the real environment still wins over the
file, and a command-line flag over both.

**It shares a signing key with every other copy.** A packaged build now mints
its own on first run and keeps it beside the database.

Two older entries on the problem list closed on the way. SQLite ran on the
default journal with no busy timeout, which means one writer blocks every
reader and a second writer does not queue — it raises *database is locked* and
the person loses what they typed. It opens in WAL with a timeout now. And the
debugger was opt-out: forget `--no-debug` and Werkzeug's console is on a
machine other people can reach. It is `--debug` now, and off unless asked for.
A packaged copy serves through waitress rather than Flask's development
server; the application's own dependency list is still Flask and PyJWT, since
waitress is imported only if it is there.

### CALMS — 1,250 checks
The portal is now the **Competition, Accommodation, Logistic Management
System**, short form **CALMS**, and in Thai
**ระบบบริหารจัดการการแข่งขัน ที่พักและขนส่ง**. The old name described who built
it; this one describes what it does, which is the more useful thing for a
federation reading a sign-in page to know.

The rename itself was the two environment defaults the README has promised
since the last one, plus one line in the Thai table. What took the rest of the
work was the places that had quietly written a name down instead of reading
it:

The staff role was labelled `TransCOM staff`, which made the label wrong for
anybody else running this and left it untranslated, since the Thai table had
no entry for it. It is now `Staff`, which the table has had all along.

The public receipt-checking endpoint — the one an outsider holding a receipt
calls to see whether it is real — named the company in a string literal. Set
`PORTAL_COMPANY_NAME` and every document in the system followed it except that
one, which is the single place where the name is being read by somebody with
a reason to doubt it. It reads the setting now, and a check pins it there.

The Thai review sheet greeted its reader with a hard-coded short name, on the
one document that goes to an outsider; it reads the setting too.

The company keeps its own name. The system's name travels and the company's
does not, and they are separate settings for that reason.

1,250 checks, twenty-one pages free of script errors, thirty-six screens
walked in both languages, Thai coverage unchanged at 97%.

### The inline styles that were fighting the stylesheet — 1,249 checks
A new stylesheet only governs what no inline style overrides, and there were
699 of those. Most are not decoration and were left where they are: 226
`display:none` that scripts toggle, 27 values computed into the markup, the
status colours that already read from custom properties, and the column widths
that hold a data table's shape. Removing any of those breaks something.

Two shapes were worth a name. `font-size:12.5px` appeared 53 times and
`font-size:13px` ten more — small print pinned to the type scale the
stylesheet used to have, which is exactly what stops a new scale from
arriving. And `margin-top:-6px` appeared 57 times, always on a muted line
that belongs to the heading above it. They are now `.fine` and `.sub`, two
rules in the stylesheet, and 118 attributes are gone. Pinned font sizes fell
from 79 to 16, and the sixteen that remain are the point sizes that give an
accreditation card its printed geometry.

The rewrite had a bug that is worth writing down. Finding an element's class
attribute with `class="([^"]*)"` is right until the class is a template
expression — `class="${x ? "field-error" : "muted"}"` — where the pattern
stops at the first quote *inside* the expression. One element in the water
quality panel came out as `class="${x ?  fine"field-error"...`, which is not
JavaScript, and the competition page stopped running. The sweep that had
passed twice did not visit that page; a per-page error check did. The static
class now sits before the expression, where it cannot be swallowed.

Checked by comparing, not asserting: every pane of the competition page was
opened on this build and on the one before it, and all eighteen render the
same visible content to the character. 1,249 checks, twenty-one pages checked
for script errors, thirty-six screens walked across three roles in English and
Thai.

### A stylesheet somebody else drew — 1,249 checks
The whole visual layer of this system is one stylesheet: 303 lines shared by
29 pages through a single placeholder. That makes it the one part of a 44,000
line file that can be handed to somebody else without handing over anything
else, so it was: a design kit went out with the stylesheet, twelve real pages
captured with real data, screenshots of each, and a brief. The brief mattered
more than the ask. Three of its constraints are invisible from the CSS and
each would have broken something quietly:

The Thai table is keyed on the English strings, so rewriting a button from
`Save` to `Save changes` does not reword it — it silently stops being
translated, with no error anywhere. The application binds to class names and
ids directly, so a tidier name is a broken screen. And the system is installed
on a laptop at a venue and routinely runs with no internet at all, so a
linked web font is a font that is simply absent on the day; there were zero
external requests and there still are.

What came back kept all 43 custom properties by name, dropped none of the 220
selectors, added 24, and added no external request and no new `!important`.
It brought a type scale, tables that read at a glance, focus rings a keyboard
user can follow, and a public face with some occasion to it.

Two things were changed on the way in. The new stylesheet animates a live
indicator, so a `prefers-reduced-motion` block was added: a viewer who asked
their system for less motion should not get a pulsing dot for a whole session.

The second was a bug that had been shipping for weeks. `STYLE_CSS` was a plain
triple-quoted string, and the podium rule reads `content: "\1F947"` — the gold
medal. In a non-raw Python string `\1` is an octal escape, so what reached the
browser was `chr(1)` followed by the literal text `F947`. Every public podium
has been showing a control character and four stray characters where the
medals should be. The string is now raw and the medals render.

Checked the way the last change was: 1,249 checks, thirty-six screens walked
across three roles in English and Thai with no console errors and no failed
requests, and the Thai line-height rule confirmed firing at 26.25px on a
`lang="th"` root rather than assumed.

### The translation work comes out — 1,249 checks
The portal was an order system for a translation company before it was anything
else, and it had been carrying both jobs: documents to translate on one side,
rooms and vans and pool time on the other. The translation side is now gone.

What went: the `translation` service type and its source language, target
language, word count and deadline; the *Translation & interpreting* mode a
customer could pick on the way in; the due-date rule that read a deadline; the
branch in the order form that hid the price list because a document has no
room type; the demo's two translation orders, their messages and the staff
member whose skills were language pairs. The customer modes are now the two
that are left — a training camp or visit, and a competition entry — and the
order form offers hotel, venue, transport and scheduling.

One thing deliberately stayed. The `orders` table's CHECK constraint still
lists `'translation'`, because `rebuild_table()` recreates that table around
whatever rows a database already holds, and dropping the word would mean a
portal that took translation work could not open its own history. So old
translation orders still list, still open with their attributes intact, still
show their payments and message threads, and still count in the revenue report
under their own heading — they simply cannot be joined by new ones. That was
checked against a database seeded by the previous build rather than argued
from the code: two translation orders, read back through the new one.

Found on the way and fixed: the day-sheet test asked for a fixed calendar week
in October 2026, while the demo books its rooms and vans a set number of days
from today. The week had passed, so three checks had been failing before any of
this started. The window now follows the seed, as it should have from the
first.

### A system with nothing in it — 1,248 checks
The demo is a good way to see what the system does and a poor way to find out
what it is like to arrive at. `--empty` wipes the database and leaves a single
administrator: no competitions, no federations, no orders, nobody else. The
price list and the visa routes stay, because they are reference data rather than
anybody's records and they come with the schema.

Every screen was then met with nothing in it — twenty-one pages, signed in and
signed out. None was stuck on Loading, none was blank, and nothing threw. Empty
is where first-run bugs live and no amount of testing against a seeded database
finds them.

Then the path itself, walked on an empty database: create a competition, upload
the regulation, lay down a programme, price it, and only then issue a
registration code — a federation creating its own account, redeeming the code,
and finding 118 events to enter people in. The order matters and the system
already enforced it; what it had not done was say so anywhere a person would
read before hitting it. DEMO-ACCOUNTS.md now leads with the empty system and
sets out that sequence, written from the walk rather than from the code.

The administrator's credentials come from PORTAL_ADMIN_EMAIL and
PORTAL_ADMIN_PASSWORD, and when they do not, the line that prints the default
password says to change it.

### A clean demo, every account written down, and a sweep of the Save buttons — 1,236 checks
Handed over for manual testing, so three things to make that possible.

**Every account is written down**, in DEMO-ACCOUNTS.md, generated against what
the demo actually creates rather than what the code looks like it creates — and
every one of the ten was signed in with before the file was written. Each
federation now has its own login. The first one used to be held by the business
customer, which made a tidy story about a company that also runs a team and an
untidy one for anybody signing in to see what a federation sees.

**And the Save buttons were pressed.** Every one of them, by a browser, on every
pane, as every kind of user — because the upload bug was invisible to a test
suite that talks to endpoints while a person talks to buttons. 49 buttons,
around 2,200 requests: nothing returned 5xx, nothing was wired to a missing
route, and the refusals all came back as sentences a person could act on rather
than as crashes.

One real finding, and it was in the demo. Pressing Save on the Deadlines pane
without changing anything was refused: the travel form's deadline has to be at
least fourteen days before the meet and the demo had seeded it at ten. The
deeper fault was that it could: the endpoint that sets the whole schedule at
once never applied the lead-time rule that the one-phase-at-a-time endpoint
did. Two doors into the same data with different rules, and the seed was only
where it showed. One rule now, in one place, and a check walks every seeded
deadline and saves it back unchanged — because a person who opens a pane,
changes nothing and presses Save should not be told no.

### Which sports a meet runs, and a front page somebody owns — 1,230 checks
Three things found by using the system rather than testing it, which is the
distinction that matters in all three.

**Every upload was broken in the browser.** Not the public page's — every one.
The shared `api()` helper set `Content-Type: application/json` on every request,
and a `FormData` body must not carry a content type of ours: only the browser
knows the multipart boundary it is about to generate. A request that says JSON
while carrying multipart reaches Flask as a body it cannot parse, `request.files`
is empty, and the answer is "No file was uploaded". Four features were failing
that way — the meet's banner, a picture onto a block, the certificate artwork,
and reading a boarding pass or a regulation page — and two of those had been
broken since long before this week.

The tests passed the whole time, because they post multipart straight at the
server and never go through the page's own fetch helper. That is the gap worth
naming: a server-side test of an upload proves the endpoint, not the button. The
browser sweep now presses the buttons, and the fix is one line in the helper, so
every call site was mended at once.

**The front page belonged to nobody.** It was hard-coded, so an administrator
could arrange a championship's page in detail and not change a word of the page
everybody lands on. It now has one of its own at `/site.html`, administrators
only, separate from any meet — because the front door outlives every
championship on it and is not the business of whoever is running a session on a
Tuesday. Same blocks as a meet's page, minus the ones that only mean something
inside a meet, plus two that only mean something on a front page: the grid of
championships, and the panel that sends federations to sign in.

Its own tables rather than a nullable `competition_id` on the meet's. A null
foreign key standing for "the site" reads fine on the day it is written and
traps somebody later. Until a block is added the page shows the arrangement it
shipped with, so an administrator who never opens the editor is not punished
with a blank page, and the two structural blocks arrive with their headings
already filled in — the first thing somebody does should not make the page worse
than before they touched it.

**And a meet now says which sports it runs.** This was the one that reads as
carelessness from the outside: a swimming championship was being offered a water
polo draw and an open water course to lay out. The reason was that nothing ever
asked. `disciplines` was inferred from whatever events happened to exist, and
the create form had no such field at all — so the answer was always "all of
them, just in case".

The form asks now, ticked for swimming, and the overview lets it change later.
The tabs follow: Tournament wants water polo, Open water wants open water,
Qualifying wants a timed sport. A meet that has declared nothing keeps
everything, so a half-built competition does not hide the pane somebody is on
their way to fill in, and a meet created before the question existed still knows
what it runs from the events it has — upgrading does not take an existing meet's
own programme out of its own tabs. A sport with events on the programme cannot
be unticked: dropping it would take the squad quotas and the judge counts with
it, so the refusal names the sport instead.

That last change broke one check, and the break was the useful part: applying a
programme template skipped any discipline that already had a row, meaning "do
not overwrite somebody's numbers". A declared-but-unset row is not somebody's
numbers, so the template now fills in a blank row and still leaves a filled one
alone.

### The review sheet as a workbook — 1,191 checks
The CSV the review flow wrote would not open. That is the whole failure: a file
somebody cannot open is a favour that does not get done, and the byte-order mark
had been the wrong amount of care for the problem — it fixes the encoding and
leaves the double-click.

So `--i18n-export thai-review.xlsx` writes a workbook now, using the XLSX writer
already in here for the reports. Excel opens it with nothing to think about, and
it carries its own instructions on a sheet in front of the words — in Thai,
because asking somebody to correct a Thai translation in English is asking the
wrong person to do the reading. A `.csv` name still writes a CSV.

Reading one back is not the mirror of writing it, which is where the care went.
What comes back is what *Excel* saved, not what we wrote: a shared-string table
instead of inline strings, and a cell the reviewer left alone simply absent
rather than empty. Counting the cells that happen to be present would shift
every later column one place left the moment somebody cleared a suggestion — so
the cell reference decides the column. A test builds a workbook with a gap in
exactly that place and checks the last column is still where it should be.

### Thai that reads like a person wrote it — 1,185 checks
The note on the Thai until now was that it had been written by somebody who
reads Thai and is not a native speaker, and that a native should go through it.
That was true and it was also letting the work off lightly: told the Thai
sounded robotic, the honest thing was to go and find out why.

Three separate faults, and only the first is what "robotic" usually means.

**Words that were simply wrong.** `Vegan` had been given เจ, which is a Buddhist
observance that also excludes garlic and onion — a kitchen handed that word
cooks the wrong food for somebody who asked for a vegan meal. `Later in the day`
had been given ช่วงสาย, which is late morning, all but the same as the ช่วงเช้า
it is meant to be the opposite of. `Covers` had been given จำนวนที่นั่ง, seats,
where covers means meals served. `Heat` had been given รอบคัดเลือก, which is the
preliminary round the portal already calls Round. Fourteen of these, each one a
line that told somebody something untrue.

**Sentences that carried the English word order across.** `ทำเครื่องหมายว่าอ่านแล้วทั้งหมด`
for a button that could say `อ่านทั้งหมดแล้ว`. `ฉันมีรหัสลงทะเบียน` where Thai
interfaces do not say ฉัน. `โปรดอ่านเอง` for "Read it yourself", which in Thai
reads as *go and read it yourself*. Thirty-three of those, rewritten. The house
style they were rewritten to is now written down beside the table — a button is
a verb, a label is a noun, no pronouns, no ครับ or ค่ะ, say the noun Thai needs
that English can leave out, use the word the sport already uses — so the next
hand to touch it has something to be consistent with rather than a feel.

**And the real reason it read as translated: it was a third English.** The
coverage report said 66%, which was measuring the chrome in the page markup —
but most of this interface is built in JavaScript at render time, and the label
tables on the Python side are never in the markup at all. Neither surface was
being counted. Loading every pane in a real browser in Thai and listing the text
nodes that still had Latin letters in them found around four hundred strings the
report had never seen: every entitlement on an accreditation card, every open
water start type, every technical official's title, every deliverable a
federation has to send in, most empty states, and a great many buttons. A Thai
page with English scattered through it reads as machine work whatever the
wording of any one line, and no amount of polishing the lines would have fixed
it. 399 entries added; the chrome figure is now 97% and the browser sweep found
what is left is codes, country names and the meet's own data.

**Numbers were their own class of this.** "5 orders", "Lane 3", "180 cover(s)
across 5 day(s)" can never match a dictionary keyed on whole strings, so
everything with a count in it stayed English — and that is most of a page. An
entry may now be written with `#` standing for a number, and the translator
takes the numbers out, looks the pattern up and puts them back. Eighty-one
patterns, including the standard event names, which has a property worth having:
the pattern only fires on wording the portal itself generated, so a committee
that renames an event keeps their own name untouched.

That last mechanism turned up a bug that had been there since the language
switch went in. The observer that re-translates whatever the next render puts on
the page had its own copy of the lookup, separate from the one the main walk
uses — and the copy never learned about the patterns. The two have been one
function since; the symptom had been that anything set with `.textContent` — a
count, a total, a running tally — stayed English however many entries the table
grew.

**And a way to get it properly reviewed.** `--i18n-export` writes the whole
table as a spreadsheet and `--i18n-import` reads the reviewed one back into the
source. The point is to make a native speaker's pass a coffee and a spreadsheet
instead of a job in a Python file, because otherwise it does not happen. The
export carries a byte-order mark, without which Excel opens a UTF-8 CSV as
Windows-874 and every Thai string arrives as mojibake — the sort of detail that
makes somebody quietly give up on the task. The import refuses more readily than
it applies: a suggestion for a string that no longer exists is reported rather
than guessed at, one that would leave a single Thai word standing for two
different English ones is refused outright, the result has to parse as Python
before anything is written, and the file as it was is kept as a .bak. Writing
that found a second bug: the splice used character offsets where Python's parser
reports byte offsets, and every line of this table has Thai on it, so the cut
landed in the middle of a string. The tests apply a reviewed file to a copy of
the source and check the copy is still Python.

The checks that came out of it are the ones worth keeping: no Thai word doing
duty for two unrelated English ones, nothing saying ครับ or ค่ะ, no entry
introducing a pronoun the English never had, every numbered pattern with as many
#s in the Thai as the English, and a reviewed spreadsheet that applies, is
reported, and is refused when it should be.

### A public face — 1,166 checks
Everything built so far was for somebody with an account. But most people who
ever reach this system will never have one: they are somebody's parent looking
for a start time, a federation press officer after the medal tally, a sponsor
checking their logo is up. They were being shown a sign-in form.

The front door is now a landing page — every championship whose page is up,
what is racing today, and sign in as a link on it rather than the wall in front
of it. Each meet then has a page of its own at `/live.html?id=N`, and that page
is not fixed: it is built out of **blocks the committee arranges**.

Eleven kinds of block: a hero banner, words, a photograph, a gallery, a video,
the medal tally, the latest results, what is on, news, a countdown, a row of
sponsor logos. Each is added, headed, filled in, hidden, deleted and moved up or
down from **Competition → Public page**. The meet carries its own tagline,
banner photograph and accent colour, so two championships on the same install do
not look like one website with the names changed.

The running order is saved as the whole list at once rather than a pair of ids,
because a drag that moves one block three places should be one write, not three
that could half-apply. A partial list is refused outright.

**Putting the page up is a different switch from publishing results.** A
committee wants the page live months early with a photograph and a countdown
while the racing has not happened, so `public_page` and `results_published` are
separate. A medal tally on a page whose results are not out says so rather than
showing an empty table. The timetable and the start lists, though, go public
with the page — those are what a family reads the week before, when no result
exists yet, and the two endpoints that serve them were widened to say so.

This is the part of the system a stranger reaches with no credential at all, so
the rules are narrow and each lives in exactly one place:

- **A picture is public because somebody put it on a page, and for no other
  reason.** One query decides it: `/public/media/<id>` serves an attachment only
  if a *visible* block, a gallery entry, a published news item or the meet's own
  hero points at it, and that meet's page is up. Hiding the block takes its
  picture away with it, and showing it brings it back. Everything else in the
  attachment store — passports, boarding passes, regulations — answers 404
  rather than 403, because whether it exists is not a stranger's business
  either. A public picture carries a day's cache lifetime, so hiding a block
  stops it being served at once but cannot reach into a browser that already
  has a copy — putting something on a public page is publication, and the
  README says so rather than implying it can be taken back.
- **A video is rebuilt rather than passed through.** An `<iframe>` pointing
  wherever somebody pasted is an open door. Only YouTube and Vimeo are accepted,
  the id is pulled out of whatever was given, and a fresh
  `youtube-nocookie.com/embed/<id>` is built from it — so a link carrying
  anything on the end cannot bring it along. Any other host is refused at the
  point of saving, with a sentence saying why.
- **Everything typed into a block is escaped** before it reaches a reader, and a
  blank line becomes a paragraph, so a volunteer writing a notice at 23:00 gets
  the gaps they expect without knowing what a `<p>` is.
- **An announcement is written and published separately.** An unpublished one is
  nowhere near the public page.
- **The live blocks fetch the public endpoints the scoreboard already uses**
  rather than growing a second answer to "what may a result say about a person"
  that drifts from the first.

Thirty-seven checks cover it, and the ones worth having are the negative ones: a
meet with its page off is not on the landing page and cannot be read by guessing
the address; an attachment nobody placed is 404; hiding a block takes its picture
with it; a partial running order is refused; `<script>` typed into a block comes
back escaped; a team cannot take the committee's page down or write its
announcements.

The public pages go through the same `render_page()` as everything else, so
English · ไทย works on them without either of them being edited. Two things
came out of actually looking at the Thai rather than assuming it:

The dictionary was translating the committee's own words. A block headed
"Opening" came back as วันเปิดการแข่งขัน, because that is a phrase the table
knows — the walk cannot tell a heading somebody typed from a heading the
portal shipped. Every place these pages print something a person wrote is now
marked as data: the meet's name and tagline, every block heading, the news, the
captions, the session names, the medal table and the results. Three checks hold
it there, because this is the kind of thing that comes back.

And the collision check earned its place again: "Words" as a kind of block had
been given ข้อความ, which was already "Messages", and "All championships" had
been given the Thai that "All competitions" already had. The first was two ideas
in one word; the second was a synonym the portal did not need, so the footer
link now says what the rest of the system says.

The prose on these pages is translated even though prose elsewhere is not. The
standing rule is that a paragraph explaining a rule is a translation job for a
person; these four sentences are the front door, read by the people least likely
of anyone here to read English, and short enough to hold in a dictionary
honestly.

### Give it its name — 1,124 checks
It has been called "Order Portal" since the file was uploaded, which was
accurate when it took orders and increasingly wrong as it grew into the thing
that runs a championship. It is **TransCOM General Management System**, short
form **T-GMS**.

Two forms rather than one, because they do different jobs. The long name
introduces the system — the sign-in page, the head of a letter, an email
subject — and the short one is what has to fit in a top bar and a browser tab a
hundred times a day. Somebody meeting it for the first time on the sign-in
screen reads the whole name; somebody who has been in it since seven in the
morning reads four characters.

Both are environment settings. The old name was a literal in forty-six places —
every page title, every top bar — and renaming by hand would have been a pass
through the source that the next rename repeats. `PORTAL_SYSTEM_NAME` and
`PORTAL_SYSTEM_SHORT` are read once at start-up and substituted where every
page already passes through on its way out, so changing it again is two
environment variables and a restart.

The templates now say `/*SYSTEM_SHORT*/` rather than the old name. The first
version of this swapped the literal "Order Portal" at render time and left it
in the source, which works and reads as though the old name were still the
name — a placeholder should say that it is one.

A check makes sure every page carries the name and that none carries the
placeholder, because the way a rename like this fails is quietly: one template
missed, and somebody's browser tab says `/*SYSTEM_SHORT*/`.

Thai follows: ระบบบริหารจัดการทั่วไป ทรานส์คอม for the long form, with the
initialism left in Latin the way Thai technical writing leaves initialisms
alone.

Older entries in this changelog still say "Order Portal", which is what it was
called when they were written. A changelog that renames its own history stops
being a record of what happened.

### Thai and English, switchable per person — 1,122 checks
Most of the people who will run a meet on this read Thai, and the portal was
written in English throughout. There is a switch in the top bar of every page
now, and the choice is kept against the account rather than only in the
browser, so a coordinator signing in from the pool office on the morning of the
meet gets Thai without setting it again.

The shape of the problem decided the shape of the answer. There are several
thousand user-visible strings here and most of them are not in the markup at
all — they are built in JavaScript, inside template literals, as each pane
renders. Wrapping every one of them at the source would be a month of
mechanical edits across forty thousand lines, and every pane written afterwards
would have to remember to do it too.

So the translation happens on the rendered page instead. A dictionary maps the
English string to its Thai, a walk over the document swaps any text node
matching one exactly, and an observer re-runs it on whatever the next render
puts in. A pane written a year ago is translated without being touched, and a
string nobody has got to yet stays in English rather than turning into a
missing-key marker — which is why the portal is usable at sixty-six per cent
coverage rather than needing a hundred before it ships.

Two things had to be got right. Nobody's data may be translated: a team called
"Open water" would be rewritten by a dictionary that knows that phrase, so the
walk skips any subtree marked as data and touches only the placeholder of a
field, never its value. And going back has to work, so a reverse map is built
at load — which is what makes ไทย → English return the page it came from.

The English string is the key, deliberately. It keeps the source readable, it
means a screen written before any of this existed is covered, and it makes the
untranslated case degrade to correct English.

`--i18n-report` reads the strings out of the pages themselves rather than out
of a list somebody maintains by hand, so the coverage figure cannot drift from
what is actually on screen. It is at 580 of 876 pieces of chrome. Long prose is
excluded on purpose: a paragraph explaining a rule is a job for a person.

Three things the checks caught, all of them the sort that ship quietly:

The file's own structure check found nine duplicate keys in the new dictionary
— the same silent shadowing it was built for, this time in my own table.

A check that no Thai word does duty for two unrelated English ones found
"Departs" and "Issue" both rendered ออก, which is not a round-trip problem but
a mistranslation: ออก is not how you say *issue a card*. The first version of
that check demanded every translation be unique and was wrong, because Thai has
no plural and Event/Events must stay one word; insisting otherwise would have
produced bad Thai to satisfy a test. It compares singular and plural as one
word now, and keeps a written list of the pairs that are deliberately the same.

And the switcher vanished after signing in on every page that fills its own top
bar. Putting it back is the same job as translating whatever replaced it, so it
happens in the same place.

Thai typography is not Latin typography: Thai stacks a vowel above the
consonant and a tone mark above that, so the page gives it more line height,
and it has no spaces between words, so the browser breaks on syllables rather
than anywhere.

PDFs stay in English, and that is a real limitation rather than an oversight.
The built-in Helvetica family is WinAnsi-encoded and has no Thai glyphs;
embedding a Thai font means shipping a font file and writing a TrueType
subsetter. What the code will not do is fail silently — Thai through the
Latin-1 encoder comes out as a line of question marks that reads as a broken
printer rather than a missing font, so it is marked [Thai omitted] instead.
CSV and Excel are UTF-8 and carry Thai perfectly well.

The translations were written by somebody who reads Thai but is not a native
speaker, and a Thai colleague should read the table through before this is in
front of customers. It is one dictionary in one file; correcting a line is a
one-line change.

### Give somebody something to look at — 1,110 checks
Asked how to test this, the honest first answer was: you can't, easily. Starting
the portal fresh seeds accounts, orders and the price list, and no competition
at all — so every competition page opens empty and the thirty-odd increments
that run a championship are invisible to anyone evaluating it. The right fix
was not a better set of instructions but something to open.

`--demo-meet` builds one meet end to end: four federations that register
themselves, rosters with passports and flights and dietary text, entries with
times, a published qualifying standard, the registration timeline, a team
managers' meeting, a panel of thirty-six officials rostered onto every position
of a session, a training pool with the week laid out, the buses that meet the
arrivals, and one federation's invitation letter issued.

Two decisions about it are worth recording. It goes through the portal's own
API rather than writing rows — slower, and worth it, because the demo then
passes through every validation a team manager's typing would, so a rule that
has quietly broken shows up here rather than in front of a customer. And it
does not force its way past anything: the regulation is uploaded before any
federation is invited, because refusing to invite teams until the regulation is
on file is a thing this portal *does*, and a demo that bypassed it would be
demonstrating the opposite.

The awkward cases are in it on purpose rather than a tidy sample where
everything is fine — a passport expiring too soon to travel, a swimmer on a
nationality with no visa route on file, a dietary line the portal cannot read
and names instead, a flight landing at 22:40 that misses dinner, a short-course
entry time that cannot settle a long-course standard either way.

Building it found two things, which is rather the point of it. A short-course
entry had been parked on a swimmer who is not eligible for the event, so the
"cannot be decided" verdict never appeared at all — a gap in the demo, not the
code. And one in the code: a traveller whose nationality nobody had filled in a
visa route for was being counted as *nothing outstanding*. It is not. It is
somebody's telephone call to make, and burying it among the clear travellers is
how it stays unmade until the airport. Such a traveller is a warning now, with
a check that says so.

### Put the teams in the water — 1,109 checks
The price list has sold training since the day it went in — *"FCI-01B Training
Facility Pool (Swimming) … 330 USD/Day"* — and the regulations promise shuttles
*"between hotel and the swimming training venues"*. Nothing in the portal has
ever said which team is in which lanes at what hour. Thirty federations turn up
to a pool with eight lanes and somebody sorts it out on the deck.

A pool is lanes × hours, and the allocation is the job. Lanes come from the
squad rather than from the request — about eight to a lane is what circle
swimming holds, so a team of twenty-five gets four lanes whether or not its
manager asked for six — and no instant may claim more lanes than the pool has.
What is counted is the peak across a span rather than the total booked that
day: two teams in the morning and two in the afternoon is four slots and never
more than two lanes-worth at once. Spans are half-open on purpose, so a session
ending at 08:00 hands over to one starting at 08:00 instead of clashing with
it; closed spans would refuse every back-to-back pair a pool timetable is made
of. Slots fixed by hand survive a replan, anything the water could not hold is
named with the window it needed, and the sheet re-checks itself afterwards
rather than trusting that the allocator wrote it — because the whole point of a
plan is that somebody is allowed to overrule it.

The fairness rule is the duty roster's again: whoever was given the latest
water so far gets first pick tomorrow. It went in as *between* the preference
groups only — early-preferrers first, then everybody else in fairness order,
then the teams that asked to be late — and the first real week laid out showed
what that misses. Sorting the early group by squad size handed 06:00 to the
largest federation every single day; the unfairness the rule exists to stop,
moved one level down and no less annoying to the teams behind it. Fairness now
decides *inside* each group as well as between them, and a check lays out three
days for two teams that both asked to be early and insists the early slot
changes hands.

Testing the packing took two goes as well, and both misses are worth recording
because they are the same mistake. The first check asked which team held the
first row of each day — but eight lanes hold three squads at opening time, so
"who was first" was a three-way tie that would have read as fair whatever the
code did. The second forced contention by making the squads bigger, and they
still all fitted. Only when the squads were big enough that the lanes genuinely
ran out did the check test anything: a test that never makes the code choose is
not a test of how it chooses.

### Check the qualifying times — 1,086 checks
An entry time has been stored since entries were built, and nothing has ever
checked it against anything. The Thailand Age Group regulation is blunt about
it: *"11.3 Qualifying time for every foreign swimmer."* A championship publishes
a table of standards, and a swimmer who has not been under one does not get a
lane.

Standards go in the way the regulation publishes them — per event, or by
distance, stroke, gender and age group, a blank field matching anything, so a
line given as "200 m, all strokes, Group 1" is entered once rather than six
times. Each says who it binds: everyone, foreign swimmers only, or host
swimmers only, because the host's own age-groupers usually swim on selection
while visitors swim on a time. A swimmer with no country on file is bound
rather than waved through. A time counts for twenty-four months unless
something says otherwise, and one swum outside that window is reported as too
old however fast it was.

The pool is the part worth the trouble. A short-course time is faster than the
same swimmer's long-course time, and the two regulation documents on file are
precisely that pair: one meet in a 50 m pool, one in a 25 m pool, each with its
own table. A time from the wrong pool is not converted here. Every conversion
factor in circulation is an average over a population, and applying one to a
named swimmer to decide whether they may race is a guess wearing a decimal
point.

The bias runs one way, though, which makes half of each mismatched comparison
rigorous. A 50 m time already inside a 25 m standard is in beyond argument —
that is their slower time and it is under. A 25 m time outside a 50 m standard
has missed beyond argument — even flattered, it did not get there. The other
two halves conclude nothing and say so, which sends a team manager off to find
the right time instead of sending a swimmer home on somebody's factor. A
verdict that does hold across two pools names the pool that settles it, because
"outside it" on its own reads like a plain comparison somebody will argue with.

The committee can waive any of it, on the record — a universality place, a
federation with no ranked meet to swim at, a time lost to a timing failure.
The waiver carries a name and a reason, is refused without one, and the entry
then reads *waived* rather than *qualified*: the point is that it was a
decision somebody signed rather than a check that quietly did not run.

One bug, and a quiet one worth naming. The roll joins an entry to its event, so
`a.*` claims the bare `id` and the event's is aliased away to `event_id`.
Handing that row to the standard lookup as though it were the event compared a
standard's event against an *entry* id — so every standard published against a
particular event matched nothing, and the page said "no standard for this
event" with complete confidence. A check now asserts that a standard bound to
an event is found by the event, and that the two ids differ.

### Re-test the lot at championship scale — 1,056 checks
Eight increments have gone in since the system was last measured against a real
championship, so it was run again: 30 federations, 750 people, 1,064 entries,
118 events, everybody given flights, passports, nationalities and the dietary
text a team manager actually types.

Nothing has gone quadratic. Grouping 750 flights into 43 vehicle runs takes
28 ms and reading the whole plan back 16 ms; checking 750 passports against the
visa routes takes 22 ms; the caterer's headcount across 750 eaters, twelve days
and three services a day takes 38 ms; a federation's invitation letter, every
delegate listed, takes 4 ms. Every one of the seventeen reports, in all three
formats, lands between 3 and 54 ms.

The run did turn up one thing, and it was a quiet one. Excel has always carried
every sheet of a report on its own tab, and CSV and PDF took the first and
dropped the rest. On most reports that costs a summary. On the caterer's sheet
it costs **the allergy list** — somebody downloads the meal plan as CSV and the
nut allergies are simply not in the file, with nothing to say they were left
out. So the other sheets follow the first now: in CSV after a blank line and
the sheet's name, in the PDF on a page of its own with its own column widths.
The sizes say it plainly — the meal plan's CSV went from 2.7 KB to 38.1 KB, the
athletes report from 90 KB to 182 KB, the timetable from a hundred bytes to
4.2 KB. A format that loses data without saying so is worse than one that
refuses to produce it.

### Feed everybody — 1,054 checks
The accommodation rate has always said *"inclusive of 3 Meals package/day"*,
and `dietary` has been collected on every participant since the very first
version — and nothing has ever counted either of them. The hotel wants a number
per meal per day four days before anybody lands, and that number is not heads ×
days.

Teams arrive across a day and a half and leave across another. A squad landing
at 22:40 does not eat dinner that night; one leaving for a 06:00 flight does not
eat breakfast. So every service has an opening and a closing time and somebody
is only at the table if they are settled before it closes and have not left for
the airport before it opens — using the same allowances the transport plan
already works to, the airport run in and the three-times-that a departure needs.
Counting the two ends in is how a meet pays for four hundred uneaten covers.
Counting them out by guesswork is how twenty people find nothing laid out.

Everybody is fed for their own stay, from their flights where the portal has
them and the meet's dates where it does not. A flight eight months outside the
meet, though, is not a stay: believing one would have the kitchen ordering two
hundred and sixty days of breakfast. Anything outside the meet's dates plus a
week either side, or a departure before its own arrival, falls back to the
meet's own dates and that person is named on the sheet with what is on file —
the answer to a date nobody can believe is to go and ask, not to guess quietly.

The other half is what the kitchen cooks. Free text is right where it is
collected: a team manager should be able to write "severe peanut allergy,
carries an EpiPen" without hunting for a checkbox. It is wrong where somebody
has to cook to it. So the text is read into the requirements a kitchen works in,
two in one line are both read — "halal, no seafood" is the normal case, and
reading only the first half is worse than reading neither because the person
looks handled — and a requirement another already covers is not counted twice,
since 40 halal plus 40 no-pork for the same 40 people gets 80 special meals
made. "None", "N/A" and "nil" are answers rather than requirements and stay off
the list, because a real allergy gets lost among forty people who are fine.

And anything the portal cannot place is listed by name with the words as the
team wrote them, never folded into "other: 4". A caterer can work with "Somchai
Pattanakit — severe peanut allergy". Nobody can work with "4 other". The
verbatim text sits beside every requirement on the page and on the printed
sheet, so the count is a guide and the sentence is the instruction.

The sheet was nearly unusable on the first pass, and the fix is worth recording
because it was a presentation bug rather than an arithmetic one: the special
meals were rendered as a paragraph per day — "Breakfast: 4 halal · Breakfast: 1
gluten free · Breakfast: 1 no beef · Lunch: 4 halal · …" — which is every
figure a caterer needs and none of them findable. It is one row per service now,
with a column per requirement, which is a column somebody can run a finger down.

### Get everybody into the country — 1,034 checks
The 12th Asian Age Group regulation names a document the portal did not have:
*"the federations may request the Organizing Committee for an invitation letter
to participating federations, including the names of their delegates, to assist
in the visa application process."* Building it turned out to be two jobs that
have to be kept apart, because one of them the portal can be certain about and
the other it cannot.

The certain half is arithmetic on data already on file. A passport must be six
months clear of the end of the stay — the regulation's own figure, and the one
the airline enforces at check-in rather than the embassy six weeks later — so
one that expires inside it is a blocker whatever route the traveller is on.
Six months means calendar months, counted the way a consular officer counts
them: six months before 31 August is 28 February, and 29 February in a leap
year. A stay longer than the route allows is a blocker too, because fifteen
days on arrival does not cover a three-week camp. No nationality and no
passport number are blockers as well: there is nothing to apply with. And
somebody who still has to queue at a consulate is never reported as clear — the
portal cannot know the application has been made, and calling that nothing
outstanding is exactly how a delegate gets missed.

The uncertain half is which nationalities are exempt and for how long. That is
the Ministry of Foreign Affairs' business, it moved twice in 2024 alone, and a
portal that hard-codes it is quietly wrong the first time it changes again. So
the route table is the organising committee's own data: every line carries the
date it was last checked and where that came from, and staff edit it from the
page. It arrives seeded from the regulation's own figures for the federations
whose route is not in doubt, and countries are left *out* rather than guessed
at — a nationality nobody has filled in reads as "not on file, ask the
embassy", which sends a team manager to the one office that can answer. A wrong
row would send them to an airport.

The letter itself is requested by the federation and issued by the committee,
which mints a reference an embassy can quote back — SEAAG/MAS/001 — that never
moves afterwards, because a reference that changes is worse than none. It
prints as an A4 letter over the committee's signature with the delegates listed
overleaf: name as in the passport, date of birth, nationality, passport number
and expiry, in the order a visa form asks for them, set from the spelling
already on file rather than retyped. A letter spelling a name differently from
the passport is a letter that gets the application refused. One still sitting
as a request has no reference and will not print.

One bug worth naming, caught by a test that then stayed. The stay window was
being *widened* to cover both the traveller's flights and the meet's dates,
which looks like the safe reading and is not: a swimmer who flies home on the
Tuesday of a fortnight's meet is in the country until Tuesday, and stretching
their stay to a closing ceremony they will not attend asks their passport to be
valid six months past a date that has nothing to do with them — failing a
passport that is perfectly good. Their own flight wins outright; the meet's
dates are the fallback, not a floor and a ceiling.

### Meet the flights — 1,007 checks
Flights have been on file since the boarding-pass reader was built, but meeting
them was somebody's spreadsheet. Every team sends its arrivals, they land in
clumps across a day and a half, and somebody has to turn three hundred landing
times into a list of buses with a driver, a pickup time and a passenger list.

Build the plan and the flights group themselves into runs: flights into the
same airport landing within an hour of each other share a vehicle, and the next
clump gets its own. The window is a setting. A run leaves 45 minutes after the
aircraft lands rather than at the landing time, because that is what goes on
the driver's sheet — bags and immigration come first; a departure run works
backwards from the flight instead. Runs carry a vehicle and a driver, a plate,
a meeting point and a note, and move through planned → confirmed → on the road
→ done. Rebuilding leaves alone anything already confirmed with the operator:
the plan is a proposal until somebody rings the bus company, and a booking
after. It all prints, one page per run with its passengers.

The fleet is the smallest one that seats them, fewest vehicles first and then
fewest empty seats — which is not simply the biggest type. Eleven people go in
a minibus rather than a coach, two in a car, and forty-six in a coach *and a
car* rather than two coaches.

Grouping the flights had two bugs, and both of them put a team on the pavement.
The first was order: the legs were walked in one pass by time, so a flight into
Don Mueang at 09:40 sat between two into Suvarnabhumi at 09:20 and 09:55 and
broke up a run that should have held — the airports are bucketed before
anything is compared now. The second was arithmetic dressed as a shortcut:
`minutes_between(...) or 9999` reads a gap of nought minutes as "no gap known"
and starts a new run, so two flights landing in the *same minute* at the *same
airport* were sent to different buses. Zero is a real answer and it is falsy;
the test is now explicit. Both have a regression check.

The plan also lists, separately, everybody it did not pick up — which is the
line that matters at 6am, because a flight with no run against it is a team
standing at arrivals.

### Work out the duty roster — 983 checks
The officials roster knew who was appointed and what they were licensed for,
but nobody was on a position. A meet appoints a panel for the week — the
Thailand Age Group 2026 list is seventeen people, three referees and two
starters and four judges of stroke among them — and rotates them across a dozen
sessions, and that rota was being worked out on paper the night before.

What a session needs is now a setting, defaulting to the sport's own shape and
scaling the per-lane positions to the pool. Build the rota and it fills from
whoever is appointed to each job, taking whoever has done the fewest sessions,
so nobody works twice as hard as the person beside them. A position that asks
for a licence says so, and somebody below the grade is flagged rather than
quietly accepted. Confirm people on the morning, mark them absent when they do
not turn up, and the position reopens. It all prints as the sheet that goes on
the wall by the pool.

The interesting part was the clash rule. "Nobody on two sessions the same day"
was the obvious rule and it is wrong: a chief timekeeper who does the morning
heats does the evening finals too, which is exactly how a panel of seventeen
covers four days — under the strict rule the rota could not staff a second
session and said the meet was short of eleven people it had. A clash is two
sessions that *start together*, not two on the same day. Put somebody on both
by hand and the sheet says so rather than refusing; the referee decides.

### Put the results on a board anybody can read — 957 checks
A championship exists to produce a result, and the result is public — it goes
on a board by the pool, into a press pack, onto a screen, and to families in
another country watching a stream. It was behind a login, which made the one
thing everybody wants the one thing only registered users could read.

/scoreboard.html now needs no sign-in: every meet whose results are published,
and for one of them the results by event, the medal tally, the records broken,
the start lists and the timetable, with a search so a parent can find one
swimmer.

What it shows is what a scoreboard shows — a name, a team, a time, a place —
and deliberately nothing else. The public result is cut to a named list of
fields and the suite checks it carries no key outside that list, so adding a
field to the internal result can never quietly publish it. A meet whose results
are not published answers 404 rather than 403: whether it exists is not
something an anonymous caller needs to be able to find out.

Signed out, at championship scale: the whole board of 1,064 results across 96
events is 19 ms, the medal tally 11 ms, every start list 9 ms.

Found while building it: the public timetable read three session columns by the
wrong names and 500ed. The suite now asks for the warm-up and start time of
each session by name rather than checking the key exists.

### Read the coach card, and score the routine off it — 941 checks
Artistic swimming's routines already summed into one event score, but nothing
described the routine itself — and since 2023 that is where the score comes
from.

The coach card is now the routine as declared: the elements in order, each
with its family and its difficulty from the published table. It is also a
deliverable with a deadline, so the list the organising committee needs is not
only what has come in but what has not — every team entered in an artistic
event with no card filed is named. "The Coach card can be changed until 18:00
of the day before the event", and the deadline follows each event's own session
rather than one date for the whole meet.

The score is execution plus artistic impression plus the difficulty actually
delivered, not the difficulty declared: an element performed but not as
declared takes a base mark, worth nothing towards the difficulty and leaving
the rest of the routine alone. The working is kept beside the score, and a
judged element is not rewritten by a later filing of the card.

The element table stays where it is published, the same decision as the diving
degrees of difficulty: it is long, it is revised, and copying it into this file
would be the wrong kind of confidence.

### Stop anybody having to read a password out — 925 checks
An administrator created an account, read the generated password off the
screen and passed it on, and somebody who forgot theirs had to ask staff for a
new one. During a championship that is a team manager at a hotel desk in
another country at ten at night. It was the last item but three in the "not
yet built" list, and the thing it described — emailing somebody their password
— is not worth building.

A single-use link instead. A new account gets one good for three days;
"forgotten your password?" on the sign-in page sends one good for four hours.
Only the hash of the token is stored, so a copy of the database is not a way
in. The old password keeps working until the link is used, so a reset sent by
mistake locks nobody out, and asking for a second link kills the first. The
forgotten-password form answers identically whether or not the address is
known, and goes through the same throttle as signing in, so it cannot be used
to walk a list of addresses or to mail-bomb one.

Where no mail server is configured the link comes back to the administrator to
pass on — still a link that works once, never a password. Nothing in the
system now holds or displays anybody's password at any point.

One thing it turned up: every link in every outgoing email is relative unless
PORTAL_BASE_URL is set, which makes them unclickable — true of invitations and
order notifications too, and silent until now. The outbox view says so, and so
does the server on start-up.

### A record book that carries across meets — 909 checks
Records were held per competition, so a federation running the same
championship every year retyped its record book each time, and a record set at
one meet was invisible at the next. That was the last line in the README's
"not yet built" list.

A record with no competition against it is now a standing one: it applies
everywhere, and a new meet measures against it without anybody typing it. What
a meet has done to the book is a list staff tick through — the record, the swim
that beat it, the mark it beat and by how much — and nothing moves until it is
signed off, because the commonest reason a record falls is a mistyped time.
Ratifying supersedes rather than overwrites, so a line reads as a progression:
who held it, what they did, where and when, and what took it off them.

Two things it turned up:

- Eligibility was being read off the record *type*, which is wrong the moment
  two books share one: a Singapore national record and a Thai one are both
  "NR". It is now worked out per record, so a swimmer never takes a book they
  are not in.
- A ratified record pinned the result row it was read off, which made
  re-importing that meet's results fail outright. The book has to outlive the
  rows it was read from — results are re-imported, corrected and undone all the
  time — so that reference is a plain pointer now, with a test that re-imports
  and checks the book still stands.

### Load test and re-audit the whole thing — 895 checks
No new feature: a pass over everything built so far, at championship scale.

Thirty federations, 750 people, 1,064 entries, 118 events, the whole meet
seeded into 96 start lists and then raced card by card. Everything holds:
racing all 96 events takes 1.6 s, planning a ceremony for each of the 95
decided events takes 20 ms, the whole ceremony running order with every podium
reads in 13 ms, changing the podium rule and redoing every medal in the meet
takes 16 ms, and every one of the eleven reports builds in all three formats in
between 2 and 34 ms.

Three things came out of it:

- The medal ceremony report built every ceremony twice — once for the table and
  again for the summary line. Now once.
- The file's own structural check learned a fifth mistake: a function nothing
  calls. It had been living in a throwaway script beside the repository, which
  is no use to anyone who comes later. It is also now shown to fire, by handing
  it a scrap of source with a shadowed dict key, a duplicated route and an
  orphan function planted in it — a check that never fires is
  indistinguishable from one that is broken.
- Pages are built once at import and never change, so each is now gzipped once
  and given an ETag. The heaviest page was 183 KB over the wire every time it
  loaded; it is 41 KB now, and a second visit is a 304 with no body at all.

### Run an open water race — 890 checks
Open water was on the programme as an event code and nothing else, and a sea
race is not a pool race: everybody starts together, swims laps marked by buoys,
feeds from a pontoon and is judged across a finish.

The course is now laps of a distance with turn buoys, and the arithmetic is
checked — four laps of 1,000 m against a 10 km event is flagged. The water
temperature is measured in the middle of the course at 40 cm and every reading
is kept, because the reading that stopped a race is part of the record of the
race; each comes back with what it meant, from "below 16 °C — the race cannot
be held" through compulsory wetsuits and optional wetsuits to none. The safety
cover is checked against the field actually entered: eight swimmers at one
craft per two needs four boats, and a race with three is not ready to start.

The official classification is not the order across the line. "The best records
of, only, two swimmers of each NFs will be considered in final Result and
Ranking" and "the time limit will be 30 minutes for 10km events" — both are
settings, both list who they excluded and why, and the finish order is kept
beside the classification rather than overwritten by it.

Also: a diploma for the first eight of every individual event, which the
handbooks ask for and the medals do not reach; course inspection and pre-race
briefing as meeting kinds; and a seconds-to-time formatter that carries
properly, so 59.999 seconds is 1:00.00 and not 0:60.00.

### Put the medal ceremonies in the running order — 863 checks
Every technical handbook schedules them as items between events — "102 200M
Butterfly W, Medal Ceremony 101, 103 100M Freestyle M" — and sometimes two or
three share one. The protocol team was retyping the podium out of the results
every evening.

A ceremony now sits in the running order with its events, its time, its venue
and who presents; the podium is read off the medals already awarded rather
than recomputed, so the sheet and the medal tally cannot disagree. A ceremony
for an event that has not been raced says so instead of printing an empty
podium. The whole order plans itself — one ceremony per event whose medals are
decided, slotted into that event's session — and can be re-run as more events
finish. Marking one held stamps the time. It all prints as the sheet the
protocol team holds, with a second page of everything not ready and why.

With it, the other half of the minus one rule: "only the top 2 ranked swimmers
per Federation are allowed to the award podium". That is a cap on how many of
one federation may take a medal, and it is applied where medals are decided,
so the tally moves with it; the swimmer it costs a medal is told why, and a
swimmer who finished outside the medals anyway is not. The reading already
built — one fewer medal than there were starters — stays a separate setting,
because the same document says both.

### Read the dive sheet, and do the diving arithmetic — 842 checks
Diving was on the programme and scored as if it were a swim: one number per
diver, imported from the scoring system, with nothing about how that number
came about.

A dive code is pure structure, so the portal reads it rather than asking for a
description: 5253B is a back 2½ somersaults with 1½ twists, pike. The degree
of difficulty comes off the published World Aquatics table, which is long and
revised and deliberately not reproduced here — the team copies it and the
portal only checks it is in the range the table spans, so 2.4 typed as 24 is
caught. The sheet is checked against the event: how many dives, from how many
groups, any cap on the degrees added together, all settings with the
championship shape as their default. A short sheet is kept and called not
ready rather than refused, because a team fills it in over days.

The arithmetic is the part that gets done wrong on paper between rounds, so it
is done here: seven judges lose two marks at each end, five lose one, the
three left are multiplied by the degree of difficulty; synchronised takes
eleven, three on each diver's execution and five on the timing, struck the
same way and scaled by 0.6. The working is kept beside every score, so a diver
who asks how a score was arrived at can be shown rather than told a number. A
failed dive scores nothing and is not given back, and a sheet cannot be
rewritten behind a dive already dived.

Also: a dive sheet now follows the entry rather than replacing it; the report
list stopped being counted in the tests and is now named, so adding a report
does not fail the suite and losing one still does; and every report kind is
proved to build in all three formats.

### Say who swims which leg — 813 checks
A relay entry was one row per swimmer and nothing about the order, so the
order lived on a piece of paper by the blocks. Now a leg sits on the entry,
the squad is reordered as a whole from the team page (swapping two swimmers
is one change to a team and two rows here), reserves sit on the squad without
a leg, and a half-filled squad is kept but not called ready. Where a
regulation fixes a mixed relay's makeup — "2 Male and 2 Female" — three men
and one woman is flagged rather than accepted quietly. The start list and the
race card both carry the four names in leg order, so the referee has them at
the blocks, and the order can change up to the start.

Found while testing it: copying the standard World Aquatics programme into a
competition dropped `gender_mix` and `relay_mode`, so every mixed relay
copied in had forgotten it was two men and two women, and every relay had
forgotten it was banded on the sum of the ages. Both now come across, with a
check of their own so it cannot come back quietly.

### Keep the doping control log — 798 checks
Every regulation here has the same paragraph about it, and the organising
committee's half was on a clipboard. The testing, the samples and the results
belong to the anti-doping organisation and none of that is kept here; the
logistics are what the OC owns. So: the test distribution plan, selection
against its published criteria (top finishers off the placings, the rest drawn
from everybody who swam, reproducible from a seed because an unrecorded draw
cannot be shown to have been one), notification, the chaperone, the team
official who came along, and arrival — stopping at "handed over to the testing
authority". Staff only, log and report alike.

### Give accommodation the detail the regulation gives it — 782 checks
A price and a description could not answer what a federation actually asks:
which hotel, how many stars, how many to a room, whether meals are in it,
whether the bus is in it, and how far the pool is. All of that is on the line
now, reads back as one sentence, and groups by hotel — the hotel first, then
the room in it, which is the order somebody chooses in.

### Read a flight off a boarding pass — 772 checks
The last of the three auto-fill items from the original list. A team's travel
arrives as thirty forwarded emails and every one is retyped. The string under
the barcode on a boarding pass is a published fixed-width format and reads
exactly, the same job as a passport's machine-readable zone; a line out of an
itinerary email is not a standard, so it is offered as a best reading to check
rather than trusted. Which leg it is has to be said, because a boarding pass
does not know why somebody is flying.

### Read the programme out of the regulation — 759 checks
The last outstanding item from the original list, and the one that saves the
most typing: every regulation prints its programme as a table, in one of two
shapes, and both were being retyped event by event. Paste the table in — or
upload the page and let the OCR hook read it — and it comes back as a
programme to look over before any of it is applied. It reads the event however
the document orders it, keeps each age band's wording while pulling the ages
and birth years out beside it, knows that "Open (prior to 2007)" is one bound
rather than a range, reads "Total age not exceeding 61 years" as a combined-age
relay, and counts a mixed relay once per band. Rows it could not read are shown
rather than dropped. Checked against the documents themselves: the Asian Age
Group's table reads back as 118 events across three bands and the Thailand Age
Group's as 83 across five, both matching what was reconstructed by hand.

### Run a water polo tournament — 741 checks
The portal did individual events well and had nothing at all for a tournament,
so the water polo was being run on paper beside it. The format is written down
in full — four or five teams in one group, six or more in two, three points for
a win, the winner of one group against the runner-up of the other in the
semi-finals, then play-offs for gold and bronze — and all of it is arithmetic
on a list of team names. The draw, the round-robin, the tables (points, goal
difference, goals scored, then the match between the two teams), the knockout
built off the finished tables, and the medals onto the same scoreboard as the
swimming. A single group has no knockout and says so rather than inventing one.

### Have the file check its own shape — 713 checks
Three mistakes have been made in here that nothing catches at import and that
only show up in production: a dict literal with the same key twice (which once
cost three columns on every existing database), a route registered twice (Flask
keeps the first, the second never runs), and a column added to old databases
but missing from the CREATE TABLE. The test suite now parses this file and
looks for all three, plus indexes naming columns that do not exist. Each check
was verified by breaking the file on purpose. One genuinely dead helper was
found and removed in the same pass.

### Minute the meetings, and record who was not at them — 712 checks
"The clubs must send a team manager or representative. If a club fails to send
a representative, they are considered to have accepted all agreements and
practices made at the meeting." That sentence decides whether a team can argue
afterwards, so attendance is now a record rather than a memory: every
registered team is on the roll, and one that was not represented is marked as
bound by what was agreed without it. Minutes stay with the organisers until
they circulate them, and circulating them tells every team — the absentees in
as many words. The team managers' meeting also carries the two things it is the
occasion for: withdrawals stop being free at it, and the draw is made at it,
both of which now follow from the meeting rather than being typed in twice.

### Give the meet a timetable — 698 checks
Events had a date and a number but no clock, so the withdrawal deadline assumed
nine in the morning and the start list had nothing to print above it. A session
now carries the day, the number, the start time and the events that run in it.
The warm-up window fills itself in — "warm-ups one and the half hour before the
competitions commences. The competition pool will be closed fifteen (15)
minutes before the beginning of each session" — with both intervals settings
rather than constants. Moving a session's start moves everything in it,
including every deadline worked out from it. The meet prints as a programme.

### Print the certificates — 682 checks
"Certificate of participation will be given to all swimmers." "Certificate of
Recognition will be awarded to all new record holders." Both were being typed
into a template by hand, which is where the misspelt names come from. Four
kinds now come straight out of what is already on file — participation,
achievement with the placing, recognition with the record and the mark,
appreciation with each official's function — one A4 landscape page each, for
the whole meet or one team, over the organisers' own JPEG design or inside a
plain ruled border when there is none.
*Fixed along the way: em dashes, curly quotes and ellipses were coming out of
every PDF as question marks, because the built-in fonts encode Latin-1. They
are transliterated now.*

### Type the times straight onto the start list — 666 checks
The other half of seeding. The start list comes back as a race card with the
swimmer already in every lane and one box beside each, so only the mark is
typed — on a small meet there is no scoring software to export from, and
everything else was being typed twice. Saving the card files the times, ranks
the race (dead heats share a place, a DSQ never gets one), checks every swim
against the records on file and redoes the medal tally, which closes the loop
from entries to the board. A blank lane is one nobody has typed yet, not a swim
that did not happen.

### Track the judges each team owes, and charge for the ones they don't send — 653 checks
"Each team must send a minimum of one and a maximum of two judges to
participate. If a team fails to send judges, the organizing committee will
arrange for judges them and charge 500 USD." The same obligation is written
four different ways across these regulations — water polo wants one per team
per gender, artistic swimming two, the Asian Age Group one judge *or* a
technical controller — so it is a per-discipline setting rather than a rule.
A team's judges are the people already on its own list carrying a judging
accreditation, so nothing is entered twice. Who is short, and why, is one
screen; raising the charge puts a priced line on that team's invoice, and
naming a judge later takes it off again.

### Work out the heats and lanes — 641 checks
The job between entries closing and the first race, and the one thing the
portal could read but never produce. Lanes fill from the middle outwards as
World Aquatics SW 3.1.2 says; the heats run slowest-first for timed finals
("from the slowest to fastest"), circle-seeded for preliminaries, or
fastest-first where a session needs it. Heats are filled evenly with the odd
swimmers in heat one, and an entry with no time seeds last.

A final is seeded off what actually happened in the heats, including the cap
some championships put on it — "should there be more than two (2) foreign
swimmers who finish within the top (8) positions at the Heats, only the top two
(2) fastest foreign swimmers would compete in the Final" — with the freed
places going down the list and the swimmers kept out named, with the reason.
Re-seeding after a withdrawal drops that swimmer; the referee can move anybody
by hand, and a lane already taken is refused. A whole session seeds in one
press and prints as a start list in CSV, Excel or PDF.

### Tell a recognised record from a recorded one — 615 checks
"If the athlete is an international participant, the time will not be
recognized as a Thailand National Record but will be recorded as the
Championships Record" — and for a relay, one international member is enough to
do it. Records now carry who they are open to: anyone, the record's own
country, or a named list of countries. A swim that beats a record its swimmer
cannot hold is kept and marked as recorded rather than recognised, with the
reason and the record it went into instead, on the scoreboard, in the CSV and
in the report. The Masters points table follows on its own: first place without
a recognised national record is 18 points, not 25.

### Take protests properly, deposit and all — 602 checks
Thirty minutes from the end of the event, in writing, from the team manager
only, with a deposit — returned if the protest is upheld, forfeited if it is
rejected. All of those are settings, and the clock is timed from when the race
actually ended rather than from when somebody got round to typing it, so a late
protest is marked late instead of quietly accepted. A protest against a
decision of fact is refused in the regulation's own words rather than taken and
thrown out later, and a rejection cannot be saved without its reasons, because
the team needs them to appeal.

An appeal goes to the Jury of Appeal inside a window counted from the written
decision, is filed under the protest it is against, carries no second deposit,
and cannot itself be appealed — the jury's decision is final. Each team
nominates its own jury representative off its own team list. Every deposit,
withdrawal fee and no-show penalty lands on one report for the finance desk.

### Charge withdrawals the way the regulation charges them — 580 checks
Free at the team managers' meeting, an administrative fee after it, a higher
penalty for a no-show, an hour's notice to the championship referee, all of it
waived on a medical certificate — and every one of those numbers a setting,
because diving sends withdrawals to the technical delegate, artistic swimming
wants two hours, the masters rules take the whole day with one event, and water
polo charges the federation more after the draw than before it. A team is told
what a withdrawal costs before it confirms. Pulling a whole team remembers
exactly which entries it pulled, so taking it back restores those and no
others. The fee list is a report.

Alongside it, the other half of the same page: an event that did not draw the
minimum number of entries is cancelled, the teams that were in it are told
which of their events went, and their entries reopen for the grace period the
regulation gives them — three steps that used to be three separate jobs. Where
a championship runs the minus-one rule, an event now pays one fewer medal than
it had starters.

### Put the technical panel on the entry list — 547 checks
Every regulation prints the officials' table before the programme: technical
delegate, chairperson, referees, starters, chief inspector of turns, chief
timekeeper, judges of stroke, clerk of course, recorder, announcer — with each
one's federation and licence grade. That table pastes straight in. The function
column is matched on its wording, so "Chief Inspector of Turns" and "Inspector
of Turns" don't collapse into one; the grade column reads World Aquatics gold,
silver and bronze, continental, national, club and trainee; a licence that
expires before the meet is flagged. Accrediting the panel is then one action —
TD on a TD card, a neutral official on ITO, a host official on NTO — after
which they are participants like anybody else.

### Learn from seven regulations, 2024 to 2026 — 532 checks
Read against the Thailand Age Group championships (2025, and 2026 in both 25 m
and 50 m), Thailand Masters 2025, the 46th SEA Age Group 2024, the SEA Games
technical handbooks for all five disciplines, and the 12th Asian Age Group
2026. Four things they all do that the portal could not: **event numbers**
(Masters 101/102, SEA 1–20); **relays banded on combined age** ("total age not
exceeding 61 years"), now enforced at entry with the arithmetic shown;
**artistic swimming events that are the sum of their routines** (duet =
technical + free, team + acrobatic, younger groups + figures); and **two team
rankings** — gold-medal count with records as the last tie-break, or the
Masters points table (18 for a win, 25 with a national record, relays doubled).
Age-group entries are now checked against the printed birth years.

### Take the card design as artwork, and print it properly — 515 checks
Staff upload the card artwork (SVG, PNG, JPEG, PDF), front and back, same file
or separate. Vector stays vector — nothing is re-encoded. Artwork fills, fits
or is placed by hand, with bleed for trimmed stock. Output is a print-ready PDF
(one card per page at exact millimetre size, trim marks, photo embedded at
original quality, barcode drawn as vectors) or a card-bureau zip (`cards.csv`
naming each photo, the photos, the print PDF, the artwork, a README).
*Fixed: portrait cards were coming out landscape.*

### Record what actually arrived, not just what was expected — 500 checks
Transfer advices and bank credits disagree — charges, roundings, part payments.
A payment now keeps both figures, and `/finance.html` lists every one with the
difference, mismatches first. Because the ledger is hash-chained, a correction
**re-seals** it and writes who changed what, from what, to what, into the audit
trail: a correction is an event, not an erasure.

### Add the report pack, in CSV, Excel and PDF — 488 checks
Athletes (with entries), results and medal tally (with records), financial
(invoiced against received), accommodation and rooming. A federation gets its
own team, staff get every team in one file. Excel and PDF are written from the
standard library — `.xlsx` is a zip of XML, a PDF table in a built-in font
needs no font embedding — rather than adding openpyxl and reportlab.

### Stop losing half-filled forms — 473 checks
Long forms save as they are typed and offer it back on return. A draft is
private to one person, cleared on submit, and swept after 12 hours.

### Read a passport instead of retyping it — 464 checks
The ICAO 9303 machine-readable zone is parsed with its check digits *verified* —
a digit out of place is reported, not accepted. Paste the two lines or upload a
text-layer PDF and the names, number, nationality, dates and gender come back
filled in; nothing is saved until it is accepted. No OCR engine is bundled;
`PORTAL_OCR_CMD` takes one if you install it.

### Make accreditation categories match how a championship issues them — 455 checks
The real category list, and who may assign each. A team names its own people
and can bring an accompanying judge where the discipline allows; the OC's
security, volunteers, liaison, medical, technical delegates and officials,
media and guests are the OC's alone. Every abbreviation is written out on both
sides. Squad ceilings are optional and count the way regulations write them —
one number athletes and officials share.

### Ask the customer what they came for, and stop showing them rates — 438 checks
Customers pick translation, training camp or competition, and see that.
Invoices and order history stay common to every mode. Exchange rates become
staff-only, stripped server-side so they cannot leak into a customer view.

### Take registration in parts, each with its own window — 429 checks
Intent, entry by numbers, accommodation, final entry, team list, rooming,
travel — each with its own dates, and the ordering the regulations imply
enforced. A closed form can be reopened for one team on request.

### Build the programme as a grid, with age groups that mean something — 418 checks
The programme becomes the table a regulation prints: events down the side, age
group and gender across the top, ticked cell by cell or whole rows and columns
at once. Age groups become records belonging to a discipline, carrying the
birth years an entry is checked against. The 12th Asian Age Group
Championships 2026 ships as a template — 12 age groups and all 118 swimming
events, star for star from its R&R.

### Record which edition of the rules a meet runs under — 397 checks
Each competition names its rules edition, defaulting to the World Aquatics
Competition Regulations in force 18 February 2026.

### Show a team its own results — 394 checks
An "our results" card on the team's page, and a filter on the scoreboard.

### Bill each team for its competition on its own invoice — 392 checks
A federation comes for one meet, not on monthly terms, and may not be an
organisation here at all. One invoice per team per competition, referenced,
dated to the meet, with its receipts beside it.

### Import results from the scoring systems, with medals and records — 376 checks
Lenex (`.lef`/`.lxf`) for swimming, masters and open water; CSV for ISS,
DiveRecorder and hand-scored water polo. Races match onto the programme,
swimmers onto registered athletes; unranked races get ranked, medals come from
the deciding round, and records on file flag any swim that beats them. Hy-Tek's
`.hy3` is not guessed at — the importer names the Meet Manager export to use.

### Add accreditation cards, printable at CR100/A6, and a gate check — 336 checks
Cards at real stock sizes with the category band, access zones, entitlements
and a Code 128 barcode drawn as inline SVG. What a card opens is copied onto it
at issue. `/gate.html` checks a card without signing in.

### Add competitions: regulation, programme, prices, codes and team registration — 318 checks
The whole competition side: upload the regulation, set the programme and the
prices it fixes, issue a reference code per federation, and let teams register
athletes, officials, photos, passports and entries against a live checklist.

---

## The service business

### Fix a startup failure when upgrading an older database — 264 checks
Indexes were being created before the columns they referenced.

### Source each line to its own supplier — 262 checks
Per-line vendors and costs, and a booking request that shows a supplier only
their own lines.

### Add vendor booking requests, customer itineraries and back-office exports — 256 checks

### Send notifications by email, and add a day sheet for staff — 243 checks
An outbox drained by a background worker, so a slow mail server never slows a
page, and `/today.html` gathering everything happening across every order.

### Add printable quotes, invoices and receipts, and files on an order — 225 checks

### Add rosters, rooming lists, vehicle manifests and flight movements — 215 checks
Who is on the trip, who is in which room, who is in which vehicle, and every
arrival and departure with its flight.

### Make payments verifiable — 167 checks
A customer declaring a payment is a claim, not settlement. Staff verify against
the bank; receipts carry a public check code; the payment ledger is
hash-chained so a row altered after the fact is detectable.

### Use the real exchange rate of the day, and keep it updated — 167 checks
Rates fetched daily and cached, pinned onto payments and invoices at the moment
they are issued.

### Add the service price list, multi-item orders and role-gated accounts — 144 checks
Orders become baskets priced off the published list, with the multipliers each
service is sold in. Staff accounts can only be created by an administrator.

### Fix stale assignment dropdown and mislabelled audit-trail rows
Found by walking the pages in a browser.

### Build out the order portal: quotes, payments, vendors, invoicing, messaging
The first large increment, and the first self-test suite.

---

## Running the tests

```
python3 order_portal.py --selftest
```

Every increment above ends green, offline, against a throwaway database. Most
also ended with a browser pass over every page and role.
