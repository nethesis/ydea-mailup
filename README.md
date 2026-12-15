# ydea-mailup

Reads customer email addresses from Ydea Cloud (API v2), splits them into customers and prospects, and imports them into two groups of a MailUp list.

Requires Python 3.9 or later; no external libraries.

| Script | What it does |
|-|-|
| `sync_ydea_mailup.py` | The sync, run every week by GitHub Actions or by hand: `read_ydea.py`, then `write_mailup.py` |
| `read_ydea.py` | Reads Ydea, writes `ydea-clienti.json`; on request also a CSV and the check lists for the sales agents |
| `write_mailup.py` | Imports `ydea-clienti.json` into the MailUp groups |
| `ydea_census.py` | Aggregate counts of the Ydea data, to plan the sync |

```bash
./sync_ydea_mailup.py                    # dry run: reads Ydea, shows what would change in MailUp
./sync_ydea_mailup.py --apply            # writes MailUp: weekly in GitHub Actions, or by hand
./read_ydea.py --format both --check-lists      # by hand: CSV and check lists for the sales agents
```

## Setup

```bash
cp .env.example .env
chmod 600 .env
```

Fill in `.env`; the variables can also come from the environment, which wins over the file.

| Variable | Meaning |
|-|-|
| `YDEA_ID`, `YDEA_API_KEY` | Ydea API credentials (Ydea: Settings > My Company > API) |
| `YDEA_AGENTI` | Sales agents whose companies are synced, comma-separated, case-insensitive part of the Ydea name, e.g. `rossi,bianchi` |
| `MAILUP_CLIENT_ID`, `MAILUP_CLIENT_SECRET` | MailUp API keys (Settings > Advanced settings > Developer's corner > API keys) |
| `MAILUP_USERNAME`, `MAILUP_PASSWORD` | MailUp user for the API |
| `MAILUP_LIST_ID` | Destination list: `7` (Nethesis Marketing) in production, `16` (YdeaTest) for tests |
| `MAILUP_GROUP_CLIENTI`, `MAILUP_GROUP_PROSPECT` | Optional group names, default `Ydea - Clienti` and `Ydea - Prospect` |

The MailUp user must not be an administrator. It needs access to the destination list, granted by an administrator in the MailUp console (user settings), with these rights: read the list, its groups and recipients; import recipients; add and remove recipients from groups; create groups (first run only). Right after the grant, MailUp can still answer `403 ... You cannot access to provided list.` for a few minutes.

## Running the sync

`sync_ydea_mailup.py` runs `read_ydea.py --format json`, then `write_mailup.py`, with `ydea-clienti.json` next to the script. It prints a banner on stdout; the log goes to stderr.

| Option | Meaning |
|-|-|
| `--apply` | Write to MailUp; without it, nothing is written and the script only reports what it would do |
| `--create-groups` | Create the two groups if missing: first run on a list |
| `--max-removals PERCENT` | Passed to `write_mailup.py`, see below |
| `--import-timeout MINUTES` | Passed to `write_mailup.py`, see below |
| `--env-file PATH` | Env file for both steps, default `.env` next to the script |

- If reading Ydea fails, MailUp is not touched.
- It never writes CSV files or check lists.
- A full run takes about 25 minutes: one request per company detail (about 2800) and about 600 pages of invoices. Writing MailUp takes a few minutes.
- The options are checked before the long read starts: a typo stops it at once.

Exit codes, the same for the three scripts:

| Code | Meaning |
|-|-|
| 0 | Done |
| 1 | Error during the run: Ydea or MailUp failed, import not completed in time, safety stop |
| 2 | Wrong options, configuration or input: missing variable, unreadable or too old JSON |

## Procedures

**First run on the production list.** Set `MAILUP_LIST_ID="7"`, then:

1. `./sync_ydea_mailup.py`: dry run. Check the counts and that the groups are reported as missing.
2. `./sync_ydea_mailup.py --apply --create-groups`: creates the groups and imports.
3. From then on, the weekly run keeps the groups aligned (see below). Marketing runs `./sync_ydea_mailup.py --apply` by hand only to align them before a newsletter, following [ISTRUZIONI-MARKETING.md](ISTRUZIONI-MARKETING.md) (in Italian).

**Tests.** Use list 16 (`MAILUP_LIST_ID="16"`), never list 7. To test a group move without changing Ydea, edit a copy of the JSON (for example set a company's `segmento` from `prospect` to `cliente`; a company to check has no emails in the JSON), run `./write_mailup.py --input copy.json --apply --max-age 100`, then run the sync again with the real data to move it back.

**Safety stop** (`... removals out of ... members, over the limit`): nothing was written. Check `YDEA_AGENTI` and what changed in Ydea. If the removals are expected (for example many companies renamed `xxx` at once), run again with a higher `--max-removals`.

**Import not completed** (`import ... not completed after ... minutes`): MailUp left the import queued, even after the script sent the same batch again (see Writing MailUp). Nobody was removed from the groups; the batches imported before stay imported. Run again: the first import of the new run also starts the one left queued, which only imports the same recipients again. If it happens again, ask MailUp support, quoting the import ids.

**JSON too old** (`... generated ... hours ago, more than --max-age`): `write_mailup.py` was run alone on an old file. Run `sync_ydea_mailup.py`, or `read_ydea.py` first.

**Check lists for the sales agents.** Run `./read_ydea.py --format both --check-lists`, then copy the files out of `ydea-clienti-da-verificare/` before editing or sending them: the next run with `--check-lists` empties that directory. The sales agents fix the data in Ydea; the next sync picks up the changes. See [Check lists](#check-lists).

## Weekly run

The workflow `.github/workflows/sync.yml` runs `sync_ydea_mailup.py --apply` in GitHub Actions. The scheduler of [nethesis/infra-crond](https://github.com/nethesis/infra-crond) starts it every Tuesday at 05:00 UTC, through `workflow_dispatch`. To run it by hand: Actions > Sync Ydea to MailUp > Run workflow; clear `apply` for a dry run.

- The credentials are repository secrets: `YDEA_ID`, `YDEA_API_KEY`, `YDEA_AGENTI`, `MAILUP_CLIENT_ID`, `MAILUP_CLIENT_SECRET`, `MAILUP_USERNAME`, `MAILUP_PASSWORD`. `MAILUP_LIST_ID` is a repository variable.
- The repository is public, so the job log is public too. The scripts print counts, and sales agent names only masked: the first two characters, then asterisks (`RO*********`). The workflow never uploads `ydea-clienti.json`.
- A run takes about 50 minutes in GitHub Actions. MailUp can leave an import queued for hours, so the workflow passes `--import-timeout 180` and stops the job after 300 minutes.
- A failed run, for example a safety stop, is reported by GitHub to the owner of the infra-crond token. Follow the procedures above, then run the workflow again.

## Reading Ydea

`read_ydea.py` reads:

- companies: `GET /anagrafiche`, then `GET /anagrafica/{id}` for the email, PEC, type and sales agent;
- contacts: `GET /contatti`, linked to their company by `aziendaId`;
- contracts (`GET /contratti`) and invoices of the last 24 months (`GET /documento/fatture`), for the segment;
- leads (`GET /leads`), only with `--check-lists`.

```bash
./read_ydea.py                            # JSON grouped by company
./read_ydea.py --format both --check-lists   # also CSV and the check lists
./read_ydea.py --format both --since 2026-11-01   # only records modified since that date
```

| Option | Meaning |
|-|-|
| `--format csv\|json\|both` | Output format, default `json` |
| `--output PATH` | Output path without extension, default `ydea-clienti` |
| `--check-lists` | Also write the prospect/lead list and the per-agent lists to check; reads the leads too |
| `--since YYYY-MM-DD` | Only records modified on or after that date (UTC). Not for the sync: see below |
| `--no-details` | Skip the per-company detail: no company email, PEC or sales agent |
| `--agente NAME` | Only companies of this sales agent (case-insensitive part of the Ydea name, e.g. `rossi`), and their contacts; repeat for more agents. Default: `YDEA_AGENTI` |
| `--tutti-gli-agenti` | Ignore `YDEA_AGENTI`: companies of every agent |
| `--mesi-fatture N` | A company is a customer with an active contract or an invoice in the last N months, default 24 |
| `--no-classify` | Skip contracts and invoices: no segment, no check lists |
| `--env-file PATH` | Env file, default `.env` next to the script |
| `--pause SECONDS` | Pause between requests, default 0.15 |

`--since`, `--no-details` and `--no-classify` make a partial run: the JSON has no `fuoriPerimetro`, so the sync removes nobody from the groups, and `--no-classify` gives a JSON that `write_mailup.py` refuses. The sync always makes a full run.

### Sales agent and segment

- Sales agent: the fields `agente1`…`agente5` of the company (in practice almost always `agente1`). A company is kept if one of them contains a name in `YDEA_AGENTI`. Contacts follow their company. The filter is computed at every run on purpose: a saved list of ids would go stale as companies are reassigned.
- Segment of each company, inherited by its contacts:

  | Segment | Rule |
  |-|-|
  | `cliente` | Active contract (expiry today or later, or none) or at least one invoice in the last `--mesi-fatture` months |
  | `prospect` | Ydea type `Prospect`, and not a customer |
  | `da verificare` | Everything else: no recent invoice or contract, type not `Prospect` |

  An invoice or a contract wins over the Ydea type: a company with type `Prospect` and a recent invoice is a customer, so nobody needs to change the type from `Prospect` to `Cliente` (the Business integration does not allow it). Only contracts and invoices recorded in Ydea count. A prospect that Ydea recreates as a customer becomes `cliente` at its first invoice or contract.
- Former customers: a company whose name starts with `xx` (any case, so `xxx` too, e.g. `xxACME SRL`, `xxxACME SRL` or `XXX_ACME SRL`) is deleted or a former customer. It is left out of every output with its contacts, whatever its invoices or contracts. A real name starting with `xx`, such as `XXL SRL`, is left out too.
- The script prints on stderr a per-agent table (companies, with email, customers, prospects, to check, contact emails; a company with two agents counts for both) and the totals. Agent names are masked: first two characters, then asterisks.

### Check lists

Written with `--check-lists`, on a full run only. With `--agente`, they hold that agent's companies and leads only.

- `ydea-clienti-da-verificare/<agent>.csv`: one file per sales agent with the companies `da verificare`, also those without email (columns `anagrafica_id`, `ragione_sociale`, `partita_iva`, `email`, `contatti_con_email`, `agente`, `tipo`, `data_modifica`). `senza-agente.csv` holds the companies without an agent. The sales agent fixes each company in Ydea: prefix `xxx` for a former or closed customer, another agent for a company now followed by someone else, the contract for a customer, the email. The CSV files already in the directory are removed at every run.
- `ydea-clienti-prospect-lead.csv`: every company with type `Prospect`, with its segment, and every Ydea lead (`fonte` = `lead`). Leads are never imported into MailUp.

### Output files

Only records with an email address are written: companies with an empty `email` (even if they have a PEC address) and contacts with an empty `email` are left out.

CSV: one row per company and one row per contact, with columns `fonte` (`anagrafica` or `contatto`), `anagrafica_id`, `ragione_sociale`, `partita_iva`, `contatto_id`, `nome`, `cognome`, `ruolo`, `email`, `pec`, `agente`, `tipo` (Ydea type), `segmento` (empty with `--no-classify`), `data_modifica`.

JSON: `generato` (generation time, checked by `write_mailup.py`), `filtroAgenti`, and the companies with their contacts nested under `contatti`, plus `agenti`, `tipo`, `segmento`, `contrattoAttivo` and `fatturaRecente` on each company. A contact whose company is not in the output (no email, or unchanged with `--since`) appears under a company entry with only `id`, `ragioneSociale` and `partitaIva`. The JSON holds in clear only the emails that MailUp imports. A company to check keeps no email, PEC or contacts, only `emailNonImportate`, the number of its emails. `contattiSenzaAnagrafica` is the number of contacts without a company, which are never imported; with `YDEA_AGENTI` it is always 0, because such a contact has no sales agent.

On a full run the JSON also has `fuoriPerimetro`: the emails Ydea knows that are not imported, as salted SHA-256 hashes (`sale` and `sha256`). They are the company and contact emails of other sales agents (partners included), of `xx`/`xxx` companies and of companies to check, minus any address that is also imported. The salt is new at every run. A hash cannot be read back, but anyone who already has an address can check whether it is in the list: the file stays private.

## Writing MailUp

`write_mailup.py` imports the JSON into one MailUp list:

- segment `cliente`: company and contact emails into the group `Ydea - Clienti`
- segment `prospect`: company and contact emails into the group `Ydea - Prospect`
- segment `da verificare`, and contacts without a company: not imported

An email field of Ydea that holds more than one address, separated by `;`, `,` or spaces, is split: each address is imported, and checked against `fuoriPerimetro`, on its own. MailUp would reject the whole field as one invalid address.

Contacts get the MailUp fields nome, cognome and azienda; companies get azienda. The fields are matched by description (`nome`/`name`, `cognome`/`surname`, `azienda`/`company`); a field that is not found is left out, with a warning.

```bash
./write_mailup.py                          # dry run: counts, checks login, fields, groups, moves and removals
./write_mailup.py --apply --create-groups  # first real import, creates the groups if missing
./write_mailup.py --apply                  # later imports
```

| Option | Meaning |
|-|-|
| `--input PATH` | JSON written by `read_ydea.py`, default `ydea-clienti.json` |
| `--apply` | Write to MailUp; without it, only report |
| `--create-groups` | Create the groups if missing |
| `--max-age HOURS` | Refuse a JSON generated more than this many hours ago, default 12 |
| `--max-removals PERCENT` | Safety stop: refuse to write if the removals from a group exceed this share of its members, default 10 (10 removals are always allowed) |
| `--import-timeout MINUTES` | Stop if an import is not completed within this time, default 30 |
| `--batch-size N` | Recipients per import, default 500 |
| `--poll SECONDS` | Seconds between import status checks, default 5 |
| `--env-file PATH` | Env file, default `.env` next to the script |

Behaviour:

- Dry run by default: nothing is written to MailUp without `--apply`.
- Adds and updates. Nobody is ever unsubscribed from the list: every change is a removal from a group (`DELETE Console/Group/{id}/Unsubscribe/{recipient}`), and the recipient stays subscribed to the list. Marketing sends to the groups, never to the whole list.
- Group moves: a recipient that Ydea now puts in the other segment leaves its old group.
- Out of scope: a recipient whose email is in `fuoriPerimetro` leaves both groups. This covers a customer moved to another sales agent or to a partner, a former customer renamed `xx` or `xxx`, and a customer without invoices for 24 months.
- Unknown to Ydea: a recipient that Ydea does not know at all (added by hand in MailUp, company deleted from Ydea, email changed in Ydea) stays in its group; the script reports how many. Do not add recipients by hand to the `Ydea - ...` groups.
- Safety stop: the removals are planned before the import; if they exceed `--max-removals`, the script stops before writing anything. A wrong `YDEA_AGENTI` would otherwise empty the groups.
- A JSON without `fuoriPerimetro` (partial run) removes nobody from the groups, except for group moves.
- An email in both segments (for example an address shared by two companies) goes to `Ydea - Clienti` only. The same email in more than one Ydea record is imported once; the first record wins.
- Recipients already unsubscribed in MailUp stay unsubscribed: the import never sets `ConfirmEmail`, and MailUp does not resubscribe them. New recipients are imported as subscribed, without a confirmation email.
- Empty Ydea values are not sent, so they never blank a field already filled in MailUp.
- Imports run in batches, one at a time, because MailUp runs one import at a time, 15 seconds apart. MailUp can leave an import queued, for hours, until the next import on the same list arrives; it happened to imports sent right after the previous one completed. So if an import is still queued after 2 minutes, the script sends the same batch again, at most 3 times: the new import starts the queued one and imports the same recipients, so it changes nothing. While an import is queued, MailUp can answer `400 ... Cannot access to provided import.`: the script keeps waiting. An import not completed within `--import-timeout` minutes stops the script with an error, before any removal.

## Network errors

- Both clients log in again once on a `401` (the Ydea token lasts one hour).
- Ydea calls are retried with backoff on `429`, `5xx`, connection errors, read timeouts and dropped connections, up to 4 attempts.
- MailUp calls are retried on `429` and `5xx` (including "another import is running") and on connection errors. After a read timeout or a dropped connection, only reads and removals are retried: a POST may already have run, and repeating it could start a second import or create a duplicate group.

## Census

`ydea_census.py` prints aggregate counts only, never names or addresses: company types (`tipo`), `optIn` values, lead states, email duplicates and overlaps between companies, contacts and leads.

```bash
./ydea_census.py                # detail of a random sample of 300 records per entity
./ydea_census.py --sample 0     # detail of every record (slow)
./ydea_census.py --no-leads
```

Company type and `optIn` are not in the list endpoints, so they come from the detail of the sampled records.

## Personal data

The output files (`ydea-clienti.*`, `ydea-clienti-prospect-lead.csv`, `ydea-clienti-da-verificare/`) and `.env` hold personal data and credentials. They are created with mode 600 and ignored by git. Do not share them, except the check lists sent to the sales agent they belong to.
