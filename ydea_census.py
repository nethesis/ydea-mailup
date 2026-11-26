#!/usr/bin/env python3
"""Census of the Ydea customer data, to plan the MailUp sync.

Prints aggregate counts only, never names or email addresses:
  - the catalogues of company types and lead states (GET /anagrafiche/info,
    GET /lead/info)
  - companies by type, with how many have an email and the optIn values
  - contacts and leads by optIn, state and email presence
  - email quality: duplicates, invalid formats, overlaps between sources

Fields that the list endpoints do not return (company type, optIn) are read
from the detail of a random sample of records, size set by --sample.

Credentials: same as ydea_clienti.py (YDEA_ID, YDEA_API_KEY, .env file).
"""

import argparse
import json
import os
import random
import re
import sys
import time
from collections import Counter

from ydea_clienti import (
    DEFAULT_BASE_URL,
    YdeaClient,
    YdeaError,
    load_env_file,
    log,
    unwrap,
)

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
CATALOGUE_KEYS = {
    "/anagrafiche/info": ("tipo", "origine", "fonte", "settore"),
    "/lead/info": ("stato", "tipologia", "origine"),
}


def label(value):
    """A short, countable label for a field value."""
    if value is None:
        return "(missing)"
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        value = value.strip()
        return value[:40] if value else "(empty)"
    return type(value).__name__


def email_of(record, *keys):
    for key in keys:
        value = (record.get(key) or "").strip().lower()
        if value:
            return value
    return ""


def print_counter(title, counter, indent="  "):
    print(f"{indent}{title}:")
    for value, count in counter.most_common():
        print(f"{indent}  {value}: {count}")


def print_table(title, groups):
    """groups: {label: Counter with keys total, email, optin}"""
    print(f"  {title}:")
    print(f"    {'value':<32} {'total':>7} {'email':>7} {'optIn':>7}")
    for value, c in sorted(groups.items(), key=lambda item: -item[1]["total"]):
        print(f"    {value:<32} {c['total']:>7} {c['email']:>7} {c['optin']:>7}")


def is_opt_in(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "si", "sì", "yes", "y", "s"}
    return False


def sample_details(client, records, path_fmt, size, pause, name):
    """Read the detail of a random sample of records (size 0 = all)."""
    if not records:
        return []
    chosen = records if size == 0 or size >= len(records) else random.sample(records, size)
    log(f"{name}: reading {len(chosen)} details of {len(records)}")
    details = []
    for index, record in enumerate(chosen, 1):
        merged = dict(record)
        merged.update(unwrap(client.get(path_fmt.format(id=record["id"]))))
        details.append(merged)
        if index % 100 == 0:
            log(f"  {name} details: {index}/{len(chosen)}")
        time.sleep(pause)
    return details


def catalogues(client):
    print("== Catalogues ==")
    for path, keys in CATALOGUE_KEYS.items():
        try:
            body = client.get(path) or {}
        except YdeaError as err:
            print(f"  {path}: {err}")
            continue
        for key in keys:
            text = json.dumps(body.get(key), ensure_ascii=False)
            print(f"  {path} {key}: {text[:600]}{'…' if len(text) > 600 else ''}")
    print()


def companies(client, args):
    records = list(client.paginate("/anagrafiche", {}, args.pause, "anagrafiche"))
    print("== Anagrafiche ==")
    print(f"  total: {len(records)}")
    if not records:
        print()
        return records, (set(), "all")
    print(f"  list fields: {', '.join(sorted(records[0]))}")
    list_emails = {email_of(r, "email") for r in records} - {""}
    if "email" in records[0]:
        print(f"  with email (list): {sum(1 for r in records if email_of(r, 'email'))}")

    details = sample_details(client, records, "/anagrafica/{id}", args.sample, args.pause, "anagrafiche")
    groups = {}
    for d in details:
        c = groups.setdefault(label(d.get("tipo")), Counter())
        c["total"] += 1
        c["email"] += bool(email_of(d, "email"))
        c["optin"] += is_opt_in(d.get("optIn"))
    print(f"  detail sample: {len(details)} of {len(records)}")
    print_table("by tipo", groups)
    print_counter("optIn values", Counter(label(d.get("optIn")) for d in details))
    print(f"  with email: {sum(1 for d in details if email_of(d, 'email'))}, "
          f"with PEC only: {sum(1 for d in details if not email_of(d, 'email') and email_of(d, 'pec'))}")
    print()
    if not list_emails:
        # Only the sampled companies are known: the overlap is a lower bound.
        source = "all" if len(details) == len(records) else "sample"
        return records, ({email_of(d, "email") for d in details} - {""}, source)
    return records, (list_emails, "all")


def contacts(client, args):
    records = list(client.paginate("/contatti", {}, args.pause, "contatti"))
    print("== Contatti ==")
    print(f"  total: {len(records)}")
    if not records:
        print()
        return records
    print(f"  list fields: {', '.join(sorted(records[0]))}")
    print(f"  with email: {sum(1 for r in records if email_of(r, 'email'))}")
    print(f"  without company (aziendaId empty): {sum(1 for r in records if not r.get('aziendaId'))}")
    print(f"  Customer Portal users: {sum(1 for r in records if r.get('isCustomerPortal'))}")

    details = sample_details(client, records, "/contatto/{id}", args.sample, args.pause, "contatti")
    print(f"  detail sample: {len(details)} of {len(records)}")
    groups = {}
    for d in details:
        c = groups.setdefault(label(d.get("optIn")), Counter())
        c["total"] += 1
        c["email"] += bool(email_of(d, "email"))
        c["optin"] += is_opt_in(d.get("optIn"))
    print_table("by optIn value", groups)
    print_counter("convertitoDaLead", Counter(label(d.get("convertitoDaLead")) for d in details))
    print()
    return records


def leads(client, args):
    try:
        records = list(client.paginate("/leads", {}, args.pause, "leads"))
    except YdeaError as err:
        print(f"== Lead ==\n  {err}\n")
        return []
    print("== Lead ==")
    print(f"  total: {len(records)}")
    if not records:
        print()
        return records
    print(f"  list fields: {', '.join(sorted(records[0]))}")
    details = sample_details(client, records, "/lead/{id}", args.sample, args.pause, "lead")
    print(f"  detail sample: {len(details)} of {len(records)}")
    for field in ("stato", "tipologia"):
        groups = {}
        for d in details:
            c = groups.setdefault(label(d.get(field)), Counter())
            c["total"] += 1
            c["email"] += bool(email_of(d, "contattoEmail", "email"))
            c["optin"] += is_opt_in(d.get("optIn"))
        print_table(f"by {field}", groups)
    print_counter("optIn values", Counter(label(d.get("optIn")) for d in details))
    print()
    return records


def email_quality(companies_known, contact_records, lead_records):
    company_emails, company_source = companies_known
    contact_emails = [email_of(r, "email") for r in contact_records]
    contact_emails = [e for e in contact_emails if e]
    lead_emails = {email_of(r, "contattoEmail", "email") for r in lead_records} - {""}
    per_email = Counter(contact_emails)
    unique = set(per_email)

    print("== Email (contatti) ==")
    print(f"  addresses: {len(contact_emails)}, unique: {len(unique)}")
    print(f"  shared by more than one contact: {sum(1 for n in per_email.values() if n > 1)}")
    print(f"  invalid format: {sum(1 for e in unique if not EMAIL_RE.match(e))}")
    print(f"  also used by a company (anagrafica): {len(unique & company_emails)}"
          + (" (detail sample only, at least this many)" if company_source == "sample" else ""))
    print(f"  also used by a lead: {len(unique & lead_emails)}")
    print(f"  lead emails not on any contact: {len(lead_emails - unique)}")
    print()


def parse_args():
    script_dir = os.path.dirname(os.path.abspath(__file__))
    parser = argparse.ArgumentParser(
        description="Print aggregate counts of the Ydea customer data (no personal data).")
    parser.add_argument("--sample", type=int, default=300,
                        help="details to read per entity, random sample; 0 = all (default: 300)")
    parser.add_argument("--no-leads", action="store_true", help="skip the leads")
    parser.add_argument("--env-file", default=os.path.join(script_dir, ".env"),
                        help="env file with YDEA_ID and YDEA_API_KEY (default: .env next to the script)")
    parser.add_argument("--pause", type=float, default=0.15,
                        help="seconds between requests (default: 0.15)")
    return parser.parse_args()


def main():
    args = parse_args()
    if args.sample < 0:
        log("--sample must be 0 or more")
        return 2
    load_env_file(args.env_file)
    company_id = os.environ.get("YDEA_ID")
    api_key = os.environ.get("YDEA_API_KEY")
    if not company_id or not api_key:
        log("YDEA_ID and YDEA_API_KEY are required (environment or --env-file)")
        return 2

    client = YdeaClient(os.environ.get("YDEA_BASE_URL", DEFAULT_BASE_URL), company_id, api_key)
    try:
        client.login()
        catalogues(client)
        _, companies_known = companies(client, args)
        contact_records = contacts(client, args)
        lead_records = [] if args.no_leads else leads(client, args)
        email_quality(companies_known, contact_records, lead_records)
    except YdeaError as err:
        log(f"error: {err}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
