# ydea-mailup

Reads customer email addresses from Ydea Cloud (API v2), splits them into customers and prospects, and imports them into MailUp.

- Companies: `GET /anagrafiche`, fields `email` and `pec`
- Contacts: `GET /contatti`, field `email`, linked to their company by `aziendaId`

Requires Python 3.9 or later; no external libraries.

Three scripts:

| Script | What it does |
|-|-|
| `sync_ydea_mailup.py` | The command to schedule and to run on request: `read_ydea.py`, then `write_mailup.py` |
| `read_ydea.py` | Reads Ydea, writes `ydea-clienti.json`; on request also a CSV and the check lists for the sales agents |
| `write_mailup.py` | Imports `ydea-clienti.json` into the MailUp groups |

```bash
./sync_ydea_mailup.py                    # dry run: reads Ydea, shows what would change in MailUp
./sync_ydea_mailup.py --apply            # weekly run and run on request
./sync_ydea_mailup.py --apply --create-groups   # first run on a new list
./read_ydea.py --format both --check-lists      # by hand: CSV and check lists for the sales agents
```

`sync_ydea_mailup.py` stops if reading Ydea fails, and never writes CSV files or check lists. It takes `--apply`, `--create-groups`, `--max-removals`, `--import-timeout` and `--env-file`.

## Setup

```bash
cp .env.example .env
chmod 600 .env
# fill YDEA_ID and YDEA_API_KEY (Ydea: Settings > My Company > API)
```

The variables can also come from the environment.

`YDEA_AGENTI` (comma-separated, e.g. `gaggiano,angelini`) keeps only the companies of those sales agents, and their contacts and leads. Today the newsletter covers the companies of Gaggiano and Angelini only. The JSON records the filter in `filtroAgenti`, and `write_mailup.py` prints it.

## Usage

```bash
./read_ydea.py                            # everything, JSON grouped by company
./read_ydea.py --format both --check-lists   # also CSV and the check lists
./read_ydea.py --format both --since 2026-11-01   # only records modified since that date
```

Options:

| Option | Meaning |
|-|-|
| `--format csv\|json\|both` | Output format, default `json` |
| `--output PATH` | Output path without extension, default `ydea-clienti` |
| `--since YYYY-MM-DD` | Only records modified on or after that date (UTC) |
| `--no-details` | Skip the per-company detail: no company email, PEC or sales agent |
| `--agente NAME` | Only companies of this sales agent (case-insensitive part of the Ydea name, e.g. `gaggiano`), and their contacts; repeat for more agents. Default: `YDEA_AGENTI` |
| `--tutti-gli-agenti` | Ignore `YDEA_AGENTI`: companies of every agent |
| `--mesi-fatture N` | A company is a customer with an active contract or an invoice in the last N months, default 24 |
| `--no-classify` | Skip contracts and invoices: no segment, no check lists |
| `--check-lists` | Also write the prospect/lead list and the per-agent lists to check; reads the leads too |
| `--env-file PATH` | Env file, default `.env` next to the script |
| `--pause SECONDS` | Pause between requests, default 0.15 |

## Sales agent and segment

- Sales agent: the fields `agente1`…`agente5` of the company (in practice almost always `agente1`). Contacts inherit the agent of their company.
- Segment, inherited by the contacts of the company:

  | Segment | Rule |
  |-|-|
  | `cliente` | Active contract (expiry today or later, or none) or at least one invoice in the last `--mesi-fatture` months |
  | `prospect` | Ydea type `Prospect`, and not a customer |
  | `da verificare` | Everything else: no recent invoice or contract, type not `Prospect` |

  An invoice or a contract wins over the Ydea type: a company with type `Prospect` and a recent invoice is a customer. This only sees contracts and invoices recorded in Ydea.
- Former customers: in Ydea, a company whose name starts with `xx` (any case, so `xxx` too, e.g. `xxACME SRL`, `xxxACME SRL` or `XXX_ACME SRL`) is deleted or a former customer. A real name starting with `xx`, such as `XXL SRL`, is left out too. The script leaves these companies and their contacts out of every output, MailUp and check lists included, whatever their invoices or contracts.
- The script prints a per-agent table on stderr: companies, companies with email, customers, prospects, companies to check, contact emails. A company with two agents counts for both.
- Reading the invoices takes about 10 minutes (about 600 pages for 24 months); `--no-classify` skips it.
- With `--since`, contacts of companies not modified since that date have no known agent: do not combine `--since` and `--agente` for a full list.

The filter is computed from Ydea at every run on purpose: a saved list of customer ids would go stale as companies are reassigned or contracts expire.

## Check lists

Two outputs are meant for the sales agents, to fix the data in Ydea:

- `ydea-clienti-prospect-lead.csv`: every company with type `Prospect`, also those that are customers (column `segmento`, to spot the type to fix), and every Ydea lead (`fonte` = `lead`). Leads are not imported into MailUp.
- `ydea-clienti-da-verificare/<agent>.csv`: one file per sales agent with the companies `da verificare`, also those without email. The sales agent fixes each company in Ydea: prefix `xxx` for a former customer, another agent for a company now followed by someone else, the contract for a customer, the email. `senza-agente.csv` holds the companies without an agent. The CSV files already in the directory are removed at every run.

They are written only with `--check-lists`, and only on a full run: not with `--since`, `--no-details` or `--no-classify`. With `--agente`, they hold that agent's companies and leads only.

## Output

Only records with an email address are written: companies with an empty `email` (even if they have a PEC address) and contacts with an empty `email` are left out.

CSV: one row per company and one row per contact, with columns `fonte` (`anagrafica` or `contatto`), `anagrafica_id`, `ragione_sociale`, `partita_iva`, `contatto_id`, `nome`, `cognome`, `ruolo`, `email`, `pec`, `agente`, `tipo` (Ydea type), `segmento` (empty with `--no-classify`), `data_modifica`.

JSON: companies with their contacts nested under `contatti`, plus `agenti`, `tipo`, `segmento`, `contrattoAttivo` and `fatturaRecente` on each company. A contact whose company is not in the output (no email, or unchanged with `--since`) appears under a company entry with only `id`, `ragioneSociale` and `partitaIva`, without `email`, `pec` and `dataModifica`. Contacts without a company go under `contattiSenzaAnagrafica`.

On a full run (not with `--since`, `--no-details` or `--no-classify`) the JSON also has `fuoriPerimetro`: the emails Ydea knows that are not imported, as salted SHA-256 hashes (`sale` and `sha256`). They are the company and contact emails of other sales agents, of `xx`/`xxx` companies and of companies to check, minus any address that is also imported. The salt is new at every run. A hash cannot be read back, but anyone who already has an address can check whether it is in the list: the file stays private.

## MailUp sync

`write_mailup.py` imports the JSON written by `read_ydea.py` into one MailUp list:

- segment `cliente`: company and contact emails into the group `Ydea - Clienti`
- segment `prospect`: company and contact emails into the group `Ydea - Prospect`
- segment `da verificare`, and contacts without a company: not imported

Contacts get the MailUp fields nome, cognome and azienda; companies get azienda.

```bash
./read_ydea.py
./write_mailup.py                          # dry run: counts, checks login, fields, groups and group moves
./write_mailup.py --apply --create-groups  # first real import, creates the groups if missing
./write_mailup.py --apply                  # later imports
```

Behaviour:

- Dry run by default: nothing is written to MailUp without `--apply`.
- A JSON generated more than `--max-age` hours ago (default 12) is refused: run `read_ydea.py` again, or `sync_ydea_mailup.py`.
- Adds and updates. Nobody is ever unsubscribed from the list.
- Group moves: a recipient that Ydea now puts in the other segment is removed from its old group (`DELETE Console/Group/{id}/Unsubscribe/{recipient}`). Removing from a group does not unsubscribe from the list: marketing sends to the groups, never to the whole list.
- Out of scope: a recipient whose email is in `fuoriPerimetro` is removed from both groups. This covers a customer moved to another sales agent or to a partner, a former customer renamed `xx` or `xxx`, and a customer without invoices for 24 months.
- Unknown to Ydea: a recipient that Ydea does not know at all (added by hand in MailUp, company deleted from Ydea, email changed) is left in its group; the script reports how many. Do not add recipients by hand to the `Ydea - ...` groups.
- Safety stop: before writing anything, the script stops if the removals from a group exceed `--max-removals` percent of its members (default 10, at least 10 removals always allowed). A wrong `YDEA_AGENTI` would otherwise empty the groups. Raise the value only when the removals are expected.
- A JSON without `fuoriPerimetro` (partial run) removes nobody from the groups, except for group moves.
- An email in both segments (for example an address shared by two companies) goes to `Ydea - Clienti` only.
- Recipients already unsubscribed in MailUp stay unsubscribed: the import never sets `ConfirmEmail`, and MailUp does not resubscribe them on import.
- New recipients are imported as subscribed, without a confirmation email.
- Empty Ydea values are not sent, so they never blank a field already filled in MailUp.
- The same email in more than one Ydea record is imported once; the first record wins.
- Imports run in batches (`--batch-size`, default 500), one at a time, because MailUp runs one import at a time.
- An import that MailUp does not complete within `--import-timeout` minutes (default 30), for example because it stays queued, stops the script with an error. The groups are left as they are, nobody is removed: run it again later.

The MailUp fields are matched by description (`nome`/`name`, `cognome`/`surname`, `azienda`/`company`). A field that is not found is left out, with a warning.

## Census

`ydea_census.py` prints aggregate counts only, never names or addresses, to plan the MailUp sync: company types (`tipo`), `optIn` values, lead states, email duplicates and overlaps between companies, contacts and leads.

```bash
./ydea_census.py                # detail of a random sample of 300 records per entity
./ydea_census.py --sample 0     # detail of every record (slow)
./ydea_census.py --no-leads
```

Company type and `optIn` are not in the list endpoints, so they come from the detail of the sampled records.

## Notes

- According to the vendor spec, the `/anagrafiche` list returns a slim record without `email` and `pec`. When that happens, the script reads `/anagrafica/{id}` for every company, which is slow on a full run (one request per company). `--since` keeps that cost low on later runs.
- The token lasts one hour; the script logs in again once on a `401`.
- The output files hold personal data. They are created with mode 600 and ignored by git. Do not share them.
