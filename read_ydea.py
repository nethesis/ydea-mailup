#!/usr/bin/env python3
"""Read customer email addresses from Ydea Cloud (API v2).

Reads the company records (GET /anagrafiche, fields email and pec) and the
contacts (GET /contatti, field email) and writes those with an email address
to a JSON file for write_mailup.py, and on request to a CSV file. A company with only a PEC address is left out.

Each company gets a segment, inherited by its contacts:
  cliente        active contract or invoice in the last --mesi-fatture months
  prospect       Ydea type "Prospect" and not a customer
  da verificare  everything else (no recent invoice or contract, type not Prospect)

Companies whose name starts with "xx" (any case, so "xxx" too) are deleted
or former customers by convention: they and their contacts are left out of every output.

On a full run the JSON also lists, as salted SHA-256 hashes, the emails Ydea
knows that are not imported (other sales agents, "xx" companies, companies
to check): write_mailup.py removes those from its groups.

With --check-lists it also writes, for checking by hand: the prospects and
leads in one CSV, and one CSV per sales agent with the companies to check.

Credentials come from the environment or from an env file:
  YDEA_ID        company id   (Settings > My Company > API)
  YDEA_API_KEY   API key      (same page)
  YDEA_BASE_URL  optional, default https://my.ydea.cloud/app_api_v2

The output holds personal data: it is written with mode 600 and nothing but
counts is printed on the terminal.
"""

import argparse
import csv
import datetime as dt
import hashlib
import http.client
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_BASE_URL = "https://my.ydea.cloud/app_api_v2"
TOKEN_KEYS = ("token", "access_token", "jwt", "id_token")
RETRY_STATUS = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = 4

CSV_COLUMNS = [
    "fonte",
    "anagrafica_id",
    "ragione_sociale",
    "partita_iva",
    "contatto_id",
    "nome",
    "cognome",
    "ruolo",
    "email",
    "pec",
    "agente",
    "tipo",
    "segmento",
    "data_modifica",
]

SEGMENT_CUSTOMER = "cliente"
SEGMENT_PROSPECT = "prospect"
SEGMENT_CHECK = "da verificare"
# Segments that write_mailup.py imports.
IMPORTED_SEGMENTS = (SEGMENT_CUSTOMER, SEGMENT_PROSPECT)
NO_AGENT = "(no agent)"
# Name prefix that marks a deleted or former customer in Ydea, e.g. "xxACME SRL"
# or "xxxACME SRL". A real name starting with "xx" (e.g. "XXL") is caught too.
FORMER_CUSTOMER_PREFIX = "xx"

PROSPECT_LEAD_COLUMNS = [
    "fonte",
    "id",
    "ragione_sociale",
    "partita_iva",
    "nome",
    "cognome",
    "email",
    "contatti_con_email",
    "agente",
    "tipo",
    "segmento",
    "contratto_attivo",
    "fattura_recente",
    "stato_lead",
    "origine_lead",
    "data_modifica",
]

CHECK_COLUMNS = [
    "anagrafica_id",
    "ragione_sociale",
    "partita_iva",
    "email",
    "contatti_con_email",
    "agente",
    "tipo",
    "data_modifica",
]


def log(message):
    print(message, file=sys.stderr, flush=True)


def load_env_file(path):
    """Load KEY=value lines (optionally prefixed by 'export') without
    overriding variables already set in the environment."""
    if not path or not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):]
            key, sep, value = line.partition("=")
            if not sep:
                continue
            value = value.strip()
            if value[:1] in ("\"", "'") and value[0] in value[1:]:
                # a quoted value ends at its closing quote: what follows,
                # such as a comment, is not part of it
                value = value[1:value.index(value[0], 1)]
            else:
                # an unquoted value ends before " #", a comment
                value = re.split(r"\s+#", value, maxsplit=1)[0]
            os.environ.setdefault(key.strip(), value)


class YdeaError(Exception):
    pass


class YdeaClient:
    def __init__(self, base_url, company_id, api_key, timeout=60):
        self.base_url = base_url.rstrip("/")
        self.company_id = company_id
        self.api_key = api_key
        self.timeout = timeout
        self.token = None

    def _request(self, method, path, params=None, body=None, auth=True):
        url = self.base_url + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if auth:
            headers["Authorization"] = "Bearer " + self.token

        delay = 2
        for attempt in range(1, MAX_ATTEMPTS + 1):
            request = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    raw = response.read()
                    return json.loads(raw) if raw else None
            except urllib.error.HTTPError as err:
                if err.code in RETRY_STATUS and attempt < MAX_ATTEMPTS:
                    log(f"  {method} {path}: HTTP {err.code}, retry in {delay} s")
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException) as err:
                # Network errors, also those raised while reading the
                # response (read timeout, connection reset): every Ydea call
                # here can be repeated safely.
                reason = getattr(err, "reason", None) or repr(err)
                if attempt < MAX_ATTEMPTS:
                    log(f"  {method} {path}: {reason}, retry in {delay} s")
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise YdeaError(f"{method} {path}: {reason}") from err
        raise YdeaError(f"{method} {path}: too many attempts")

    def login(self):
        try:
            body = self._request(
                "POST", "/login",
                body={"id": self.company_id, "api_key": self.api_key},
                auth=False,
            )
        except urllib.error.HTTPError as err:
            raise YdeaError(f"login failed: HTTP {err.code} (check YDEA_ID and YDEA_API_KEY)") from err
        token = next((body.get(k) for k in TOKEN_KEYS if isinstance(body, dict) and body.get(k)), None)
        if not token:
            raise YdeaError("login succeeded but the response carries no token")
        self.token = token

    def get(self, path, params=None):
        """GET with one re-login on 401 (the token lasts one hour)."""
        try:
            return self._request("GET", path, params=params)
        except urllib.error.HTTPError as err:
            if err.code != 401:
                raise YdeaError(f"GET {path}: HTTP {err.code}") from err
        self.login()
        try:
            return self._request("GET", path, params=params)
        except urllib.error.HTTPError as err:
            raise YdeaError(f"GET {path}: HTTP {err.code}") from err

    def paginate(self, path, params, pause, label):
        page = 1
        while True:
            body = self.get(path, dict(params, page=page))
            objs = (body or {}).get("objs") or []
            last_page = int((body or {}).get("lastPage") or page)
            if page == 1:
                log(f"{label}: {body.get('n_results', '?')} records, {last_page} pages")
            elif page % 25 == 0:
                log(f"  {label}: page {page}/{last_page}")
            yield from objs
            if not objs or page >= last_page:
                return
            page += 1
            time.sleep(pause)


def unwrap(body):
    """Detail endpoints return the record itself; tolerate a wrapper object."""
    if isinstance(body, dict) and "id" not in body:
        for value in body.values():
            if isinstance(value, dict) and "id" in value:
                return value
    return body if isinstance(body, dict) else {}


def fetch_anagrafiche(client, params, pause, details):
    records = list(client.paginate("/anagrafiche", params, pause, "anagrafiche"))
    if not records or not details:
        if records:
            log("anagrafiche: --no-details set, so no email, PEC or sales agent")
        return records

    # The list returns a slim record without email, PEC and sales agents:
    # read each detail.
    log(f"anagrafiche: reading {len(records)} details")
    for index, record in enumerate(records, 1):
        detail = unwrap(client.get(f"/anagrafica/{record['id']}"))
        record.update(detail)
        if index % 100 == 0:
            log(f"  details: {index}/{len(records)}")
        time.sleep(pause)
    return records


def agents_of(company):
    """Sales agents of a company (fields agente1..agente5)."""
    names = []
    for slot in range(1, 6):
        name = (company.get(f"agente{slot}") or "").strip()
        if name and name not in names:
            names.append(name)
    return names


def fetch_customer_ids(client, months, pause):
    """Ids of the companies with an active contract and of those invoiced
    in the last `months` months."""
    today = dt.date.today().isoformat()
    contracts = set()
    for contract in client.paginate("/contratti", {}, pause, "contratti"):
        expiry = (contract.get("dataScadenza") or "")[:10]
        if contract.get("azienda_id") and (not expiry or expiry >= today):
            contracts.add(contract["azienda_id"])

    start = (dt.date.today() - dt.timedelta(days=round(months * 30.44))).isoformat()
    invoiced = set()
    params = {"dataDocumentoDa": f"{start}T00:00:00+00:00"}
    for invoice in client.paginate("/documento/fatture", params, pause, "fatture"):
        if invoice.get("anagraficaId"):
            invoiced.add(invoice["anagraficaId"])
    return contracts, invoiced


def fetch_leads(client, pause):
    """Leads with their detail (the list has no tipologia). Few records."""
    leads = []
    for lead in client.paginate("/leads", {}, pause, "leads"):
        lead.update(unwrap(client.get(f"/lead/{lead['id']}")))
        leads.append(lead)
        time.sleep(pause)
    return leads


def person_name(value):
    """Name of a Ydea user field: a string, an object with name parts, or
    an object {user id: name} (lead assegnatoA)."""
    if isinstance(value, dict):
        keys = ("nome", "cognome", "name", "descrizione")
        if any(k in value for k in keys):
            parts = [str(value.get(k) or "").strip() for k in keys]
        else:
            parts = [v.strip() for v in value.values() if isinstance(v, str)]
        return " ".join(p for p in parts if p)
    return str(value or "").strip()


def is_prospect_type(company):
    return (company.get("tipo") or "").strip().lower() == "prospect"


def classify(anagrafiche, contracts, invoiced):
    """Add the private keys _agenti, _contratto, _fattura, _cliente, _segmento.
    An invoice or an active contract wins over the Ydea type."""
    for company in anagrafiche:
        company["_agenti"] = agents_of(company)
        if contracts is None:
            continue
        company["_contratto"] = company.get("id") in contracts
        company["_fattura"] = company.get("id") in invoiced
        company["_cliente"] = company["_contratto"] or company["_fattura"]
        if company["_cliente"]:
            company["_segmento"] = SEGMENT_CUSTOMER
        elif is_prospect_type(company):
            company["_segmento"] = SEGMENT_PROSPECT
        else:
            company["_segmento"] = SEGMENT_CHECK


def is_former_customer(name):
    """True for a company name marked as former customer ("xx..." or "xxx..." in any case)."""
    return (name or "").strip().lower().startswith(FORMER_CUSTOMER_PREFIX)


def matches_agent(company, wanted):
    names = [name.lower() for name in company.get("_agenti", [])]
    return any(token in name for token in wanted for name in names)


def contact_emails_by_company(contatti):
    counts = {}
    for contact in contatti:
        if has_email(contact):
            counts[contact.get("aziendaId")] = counts.get(contact.get("aziendaId"), 0) + 1
    return counts


def summary_by_agent(anagrafiche, contatti, classified):
    """Per-agent counts on stderr. A company with two agents counts for both."""
    rows = {}
    contacts_by_company = contact_emails_by_company(contatti)
    keys = ("aziende", "email", "contatti_email", SEGMENT_CUSTOMER, SEGMENT_PROSPECT, SEGMENT_CHECK)
    for company in anagrafiche:
        for agent in company.get("_agenti") or [NO_AGENT]:
            row = rows.setdefault(agent, dict.fromkeys(keys, 0))
            row["aziende"] += 1
            row["email"] += has_email(company)
            row["contatti_email"] += contacts_by_company.get(company.get("id"), 0)
            if company.get("_segmento"):
                row[company["_segmento"]] += 1
    header = f"  {'agent':<26} {'companies':>9} {'w/ email':>9}"
    if classified:
        header += f" {'customers':>9} {'prospects':>9} {'to check':>9}"
    log("by sales agent:")
    log(header + f" {'contact emails':>14}")
    for agent, row in sorted(rows.items(), key=lambda item: -item[1]["aziende"]):
        line = f"  {mask_name(agent)[:26]:<26} {row['aziende']:>9} {row['email']:>9}"
        if classified:
            line += (f" {row[SEGMENT_CUSTOMER]:>9} {row[SEGMENT_PROSPECT]:>9}"
                     f" {row[SEGMENT_CHECK]:>9}")
        log(line + f" {row['contatti_email']:>14}")


def mask_name(name):
    """A sales agent name for the log, which can be public (GitHub Actions):
    the first two characters, then one asterisk per remaining character."""
    if name == NO_AGENT:
        return name
    return name[:2] + "*" * max(len(name) - 2, 0)


def has_email(record):
    return bool((record.get("email") or "").strip())


def normalize_email(value):
    return (value or "").strip().lower()


def split_emails(value):
    """The addresses of an email field, normalized. Some Ydea fields hold
    more than one, separated by ";", "," or spaces: MailUp would reject the
    whole field as one address."""
    return [e for e in re.split(r"[;,\s]+", normalize_email(value)) if e]


def record_emails(records):
    """Every address of the email fields of these records."""
    return {e for r in records for e in split_emails(r.get("email"))}


def email_hash(salt, email):
    """Salted SHA-256 of a normalized email: comparable, not readable."""
    return hashlib.sha256((salt + normalize_email(email)).encode("utf-8")).hexdigest()


def out_of_scope_hashes(all_companies, all_contacts, kept_companies, kept_contacts):
    """Hashes of the emails Ydea knows that are not imported into MailUp.

    Imported: company and contact emails of the kept companies in an imported
    segment. Every other company or contact email read from Ydea is out of
    scope, unless the same address is also imported. A fresh random salt per
    run keeps the hashes of one file from matching those of another."""
    imported_ids = {a.get("id") for a in kept_companies if a.get("_segmento") in IMPORTED_SEGMENTS}
    imported = record_emails(a for a in kept_companies if a.get("id") in imported_ids)
    imported |= record_emails(c for c in kept_contacts if c.get("aziendaId") in imported_ids)
    known = record_emails(list(all_companies) + list(all_contacts))
    out = known - imported
    salt = secrets.token_hex(16)
    return {"sale": salt, "sha256": sorted(email_hash(salt, e) for e in out)}




def build_csv_rows(anagrafiche, contatti, by_id):
    rows = []
    for a in anagrafiche:
        rows.append({
            "fonte": "anagrafica",
            "anagrafica_id": a.get("id"),
            "ragione_sociale": a.get("ragioneSociale"),
            "partita_iva": a.get("partitaIva"),
            "email": a.get("email"),
            "pec": a.get("pec"),
            "agente": " / ".join(a.get("_agenti", [])),
            "tipo": a.get("tipo"),
            "segmento": a.get("_segmento", ""),
            "data_modifica": a.get("dataModifica"),
        })
    for c in contatti:
        company = by_id.get(c.get("aziendaId"), {})
        rows.append({
            "fonte": "contatto",
            "anagrafica_id": c.get("aziendaId"),
            "ragione_sociale": company.get("ragioneSociale") or c.get("azienda"),
            "partita_iva": company.get("partitaIva"),
            "contatto_id": c.get("id"),
            "nome": c.get("nome"),
            "cognome": c.get("cognome"),
            "ruolo": c.get("ruolo"),
            "email": c.get("email"),
            "agente": " / ".join(company.get("_agenti", [])),
            "tipo": company.get("tipo"),
            "segmento": company.get("_segmento", ""),
            "data_modifica": c.get("dataModifica"),
        })
    return rows


def company_extra(company):
    """Sales agents, Ydea type and segment for the JSON output."""
    extra = {"agenti": company.get("_agenti", []), "tipo": company.get("tipo")}
    if "_segmento" in company:
        extra.update(segmento=company["_segmento"], contrattoAttivo=company["_contratto"],
                     fatturaRecente=company["_fattura"])
    return extra


def drop_unimported_emails(company):
    """Keep in clear only the emails that MailUp imports. A classified company
    outside the imported segments (a company to check) loses its email, PEC
    and contacts, and keeps only how many emails it had. Its addresses are
    already among the fuoriPerimetro hashes."""
    if "segmento" not in company or company["segmento"] in IMPORTED_SEGMENTS:
        return
    emails = [company.get("email")] + [c.get("email") for c in company["contatti"]]
    company["emailNonImportate"] = sum(len(split_emails(e)) for e in emails)
    for key in ("email", "pec"):
        company.pop(key, None)
    company["contatti"] = []


def build_json(anagrafiche, contatti, by_id, since, wanted, out_of_scope=None):
    companies = {}
    for a in anagrafiche:
        companies[a.get("id")] = {
            "id": a.get("id"),
            "ragioneSociale": a.get("ragioneSociale"),
            "partitaIva": a.get("partitaIva"),
            "email": a.get("email"),
            "pec": a.get("pec"),
            "dataModifica": a.get("dataModifica"),
            **company_extra(a),
            "contatti": [],
        }
    # Contacts without a company are never imported: only their number is
    # kept, and their addresses are among the fuoriPerimetro hashes.
    orphans = 0
    for c in contatti:
        company_id = c.get("aziendaId")
        if company_id is None:
            orphans += 1
            continue
        contact = {
            "id": c.get("id"),
            "nome": c.get("nome"),
            "cognome": c.get("cognome"),
            "ruolo": c.get("ruolo"),
            "email": c.get("email"),
            "dataModifica": c.get("dataModifica"),
        }
        if company_id not in companies:
            # The company has no email, or with --since it did not change.
            company = by_id.get(company_id, {})
            companies[company_id] = {
                "id": company_id,
                "ragioneSociale": company.get("ragioneSociale") or c.get("azienda"),
                "partitaIva": company.get("partitaIva"),
                **company_extra(company),
                "contatti": [],
            }
        companies[company_id]["contatti"].append(contact)
    for company in companies.values():
        drop_unimported_emails(company)
    document = {
        "generato": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "modificatiDal": since,
        "filtroAgenti": wanted,
        "anagrafiche": list(companies.values()),
        "contattiSenzaAnagrafica": orphans,
    }
    if out_of_scope is not None:
        document["fuoriPerimetro"] = out_of_scope
    return document


def open_private(path):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.chmod(path, 0o600)
    return os.fdopen(fd, "w", encoding="utf-8", newline="")


def write_csv(path, rows):
    write_rows(path, CSV_COLUMNS, rows)


def write_json(path, document):
    with open_private(path) as handle:
        json.dump(document, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def write_rows(path, columns, rows):
    with open_private(path) as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def yes_no(value):
    return "si" if value else "no"


def prospect_lead_rows(anagrafiche, contatti, leads):
    """Companies with Ydea type Prospect (customers included, to spot the
    type to fix) and every lead."""
    contacts_by_company = contact_emails_by_company(contatti)
    rows = []
    for a in anagrafiche:
        if not is_prospect_type(a):
            continue
        rows.append({
            "fonte": "anagrafica",
            "id": a.get("id"),
            "ragione_sociale": a.get("ragioneSociale"),
            "partita_iva": a.get("partitaIva"),
            "email": a.get("email"),
            "contatti_con_email": contacts_by_company.get(a.get("id"), 0),
            "agente": " / ".join(a.get("_agenti", [])),
            "tipo": a.get("tipo"),
            "segmento": a.get("_segmento"),
            "contratto_attivo": yes_no(a.get("_contratto")),
            "fattura_recente": yes_no(a.get("_fattura")),
            "data_modifica": a.get("dataModifica"),
        })
    for lead in leads:
        rows.append({
            "fonte": "lead",
            "id": lead.get("id"),
            "ragione_sociale": lead.get("ragioneSociale"),
            "nome": lead.get("nome"),
            "cognome": lead.get("cognome"),
            "email": lead.get("contattoEmail") or lead.get("email"),
            "agente": person_name(lead.get("assegnatoA")),
            "tipo": lead.get("tipologia"),
            "stato_lead": lead.get("stato"),
            "origine_lead": person_name(lead.get("origine")),
            "data_modifica": lead.get("dataModifica"),
        })
    return rows


def agent_file_name(agent):
    """File name of an agent's check list. A suffix such as " (A)" is
    dropped, so the variants of the same agent share one file."""
    if agent == NO_AGENT:
        return "senza-agente.csv"
    agent = re.sub(r"\s*\([^)]*\)\s*$", "", agent)
    slug = "".join(ch if ch.isalnum() else "-" for ch in agent.lower())
    return "-".join(part for part in slug.split("-") if part) + ".csv"


def write_check_lists(directory, anagrafiche, contatti, wanted):
    """One CSV per sales agent with the companies to check. A company with
    two agents goes in both files; with an agent filter, only the wanted
    agents get a file. Variants of an agent name ("NAME (A)") share the
    file of NAME, without repeating a company. Old CSV files in the
    directory are removed first, so an agent with nothing left to check has
    no file."""
    os.makedirs(directory, mode=0o700, exist_ok=True)
    for name in os.listdir(directory):
        if name.endswith(".csv"):
            os.remove(os.path.join(directory, name))
    contacts_by_company = contact_emails_by_company(contatti)
    by_file = {}
    for a in anagrafiche:
        if a.get("_segmento") != SEGMENT_CHECK:
            continue
        for agent in a.get("_agenti") or [NO_AGENT]:
            if wanted and not any(token in agent.lower() for token in wanted):
                continue
            rows = by_file.setdefault(agent_file_name(agent), {})
            if a.get("id") in rows:
                continue
            rows[a.get("id")] = {
                "anagrafica_id": a.get("id"),
                "ragione_sociale": a.get("ragioneSociale"),
                "partita_iva": a.get("partitaIva"),
                "email": a.get("email"),
                "contatti_con_email": contacts_by_company.get(a.get("id"), 0),
                "agente": " / ".join(a.get("_agenti", [])),
                "tipo": a.get("tipo"),
                "data_modifica": a.get("dataModifica"),
            }
    for name, rows in by_file.items():
        rows = sorted(rows.values(), key=lambda row: (row["ragione_sociale"] or "").lower())
        write_rows(os.path.join(directory, name), CHECK_COLUMNS, rows)
    return {name: len(rows) for name, rows in by_file.items()}


def parse_args():
    script_dir = os.path.dirname(os.path.abspath(__file__))
    parser = argparse.ArgumentParser(
        description="Read customer email addresses (companies and contacts) from Ydea Cloud.")
    parser.add_argument("--format", choices=("csv", "json", "both"), default="json",
                        help="output format (default: json, the input of write_mailup.py)")
    parser.add_argument("--output", default="ydea-clienti",
                        help="output path without extension (default: ydea-clienti)")
    parser.add_argument("--since", metavar="YYYY-MM-DD",
                        help="only records modified on or after this date (UTC)")
    parser.add_argument("--no-details", action="store_true",
                        help="skip the per-company detail: no company email, PEC or sales agent")
    parser.add_argument("--agente", action="append", default=[], metavar="NAME",
                        help="only companies of this sales agent (case-insensitive substring "
                             "of the Ydea name, e.g. rossi); repeat for more agents. "
                             "Default: YDEA_AGENTI, comma-separated")
    parser.add_argument("--tutti-gli-agenti", action="store_true",
                        help="ignore YDEA_AGENTI and read the companies of every agent")
    parser.add_argument("--mesi-fatture", type=int, default=24, metavar="N",
                        help="a company is a customer with an active contract or an invoice "
                             "in the last N months (default: 24)")
    parser.add_argument("--no-classify", action="store_true",
                        help="skip contracts and invoices: no segment, no check lists")
    parser.add_argument("--check-lists", action="store_true",
                        help="also write the prospect/lead list and the per-agent lists to check "
                             "(CSV, for the sales agents); reads the leads too")
    parser.add_argument("--env-file", default=os.path.join(script_dir, ".env"),
                        help="env file with YDEA_ID and YDEA_API_KEY (default: .env next to the script)")
    parser.add_argument("--pause", type=float, default=0.15,
                        help="seconds between requests (default: 0.15)")
    return parser.parse_args()


def main():
    args = parse_args()
    load_env_file(args.env_file)

    company_id = os.environ.get("YDEA_ID")
    api_key = os.environ.get("YDEA_API_KEY")
    if not company_id or not api_key:
        log("YDEA_ID and YDEA_API_KEY are required (environment or --env-file)")
        return 2

    params = {}
    since = None
    if args.since:
        try:
            since = dt.date.fromisoformat(args.since).isoformat()
        except ValueError:
            log(f"--since: invalid date '{args.since}', expected YYYY-MM-DD")
            return 2
        params["dataModificaDa"] = f"{since}T00:00:00+00:00"

    # --agente wins over YDEA_AGENTI; --tutti-gli-agenti ignores both.
    names = args.agente or os.environ.get("YDEA_AGENTI", "").split(",")
    wanted = [] if args.tutti_gli_agenti else [n.strip().lower() for n in names if n.strip()]
    if args.tutti_gli_agenti and args.agente:
        log("--tutti-gli-agenti and --agente exclude each other")
        return 2
    if wanted and args.no_details:
        log("--agente needs the company details: drop --no-details")
        return 2
    if wanted and since:
        log("warning: with --since, contacts of companies not modified since that date "
            "have no known agent and are left out")
    if args.mesi_fatture < 1:
        log("--mesi-fatture must be 1 or more")
        return 2

    # The check lists need the full picture: every company, its type and
    # its segment.
    check_lists = args.check_lists and not (args.no_classify or args.no_details or since)
    if args.check_lists and not check_lists:
        log("check lists not written: they need the company details and the "
            "classification, and no --since")

    client = YdeaClient(os.environ.get("YDEA_BASE_URL", DEFAULT_BASE_URL), company_id, api_key)
    leads = []
    try:
        client.login()
        anagrafiche = fetch_anagrafiche(client, params, args.pause, not args.no_details)
        contatti = list(client.paginate("/contatti", params, args.pause, "contatti"))
        contracts = invoiced = None
        if not args.no_classify:
            contracts, invoiced = fetch_customer_ids(client, args.mesi_fatture, args.pause)
        if check_lists:
            try:
                leads = fetch_leads(client, args.pause)
            except YdeaError as err:
                log(f"leads not read, the prospect list will have companies only: {err}")
    except YdeaError as err:
        log(f"error: {err}")
        return 1

    classify(anagrafiche, contracts, invoiced)
    all_anagrafiche, all_contatti = anagrafiche, contatti
    if wanted:
        anagrafiche = [a for a in anagrafiche if matches_agent(a, wanted)]
        kept = {a.get("id") for a in anagrafiche}
        contatti = [c for c in contatti if c.get("aziendaId") in kept]
        log(f"agent filter {', '.join(map(mask_name, wanted))}: {len(anagrafiche)} companies, {len(contatti)} contacts")
    # Contacts also carry their company name: with --since their company may
    # not be in the list, so check both the id and the name.
    former = {a.get("id") for a in anagrafiche if is_former_customer(a.get("ragioneSociale"))}
    contacts_before = len(contatti)
    anagrafiche = [a for a in anagrafiche if a.get("id") not in former]
    contatti = [c for c in contatti
                if c.get("aziendaId") not in former and not is_former_customer(c.get("azienda"))]
    log(f"former customers (name starting with {FORMER_CUSTOMER_PREFIX}): {len(former)} companies, "
        f"{contacts_before - len(contatti)} contacts left out")
    if not args.no_details:
        summary_by_agent(anagrafiche, contatti, contracts is not None)

    # Out-of-scope emails need every company with its email and segment:
    # a partial run (--since, --no-details, --no-classify) could list an
    # address that an unread company still imports.
    out_of_scope = None
    if not (since or args.no_details or args.no_classify):
        out_of_scope = out_of_scope_hashes(all_anagrafiche, all_contatti, anagrafiche, contatti)
        log(f"out of scope: {len(out_of_scope['sha256'])} emails known to Ydea and not imported")

    # Keep only records with an email; the full company list still resolves
    # the company name and VAT number of each contact.
    by_id = {a.get("id"): a for a in anagrafiche}
    anagrafiche_email = [a for a in anagrafiche if has_email(a)]
    contatti_email = [c for c in contatti if has_email(c)]

    written = []
    if args.format in ("csv", "both"):
        path = args.output + ".csv"
        write_csv(path, build_csv_rows(anagrafiche_email, contatti_email, by_id))
        written.append(path)
    if args.format in ("json", "both"):
        path = args.output + ".json"
        write_json(path, build_json(anagrafiche_email, contatti_email, by_id, since, wanted, out_of_scope))
        written.append(path)
    if check_lists:
        if wanted:
            # Leads have no company agent fields: keep those assigned to a wanted agent.
            leads = [l for l in leads
                     if any(token in person_name(l.get("assegnatoA")).lower() for token in wanted)]
        path = args.output + "-prospect-lead.csv"
        rows = prospect_lead_rows(anagrafiche, contatti, leads)
        write_rows(path, PROSPECT_LEAD_COLUMNS, rows)
        written.append(path)
        log(f"prospect/lead list: {len(rows) - len(leads)} companies with type Prospect, "
            f"{len(leads)} leads")
        directory = args.output + "-da-verificare"
        counts = write_check_lists(directory, anagrafiche, contatti, wanted)
        written.append(directory + "/")
        log(f"companies to check: {sum(1 for a in anagrafiche if a.get('_segmento') == SEGMENT_CHECK)}, "
            f"in {len(counts)} per-agent files")

    if contracts is not None:
        segments = {}
        for a in anagrafiche:
            segments[a["_segmento"]] = segments.get(a["_segmento"], 0) + 1
        log("segments: " + ", ".join(f"{segments.get(s, 0)} {s}"
                                     for s in (SEGMENT_CUSTOMER, SEGMENT_PROSPECT, SEGMENT_CHECK)))
    log(f"anagrafiche: {len(anagrafiche)} read, {len(anagrafiche_email)} with email written")
    log(f"contatti: {len(contatti)} read, {len(contatti_email)} with email written")
    for path in written:
        log(f"written: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
