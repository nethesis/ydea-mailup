#!/usr/bin/env python3
"""Import the Ydea customer emails into MailUp.

Reads the JSON written by `ydea_clienti.py --format json` and imports, into
one MailUp list, the emails of each company and of its contacts by segment:
  - segment "cliente"  into the group "Ydea - Clienti"
  - segment "prospect" into the group "Ydea - Prospect"
Companies "da verificare" and contacts without a company are not imported.
An email in both segments goes to Clienti only.

Group changes: a recipient that moved from one segment to the other is
removed from the old group. Removing from a group is not an unsubscription:
the recipient stays subscribed to the list. Nobody is ever unsubscribed, and
a recipient that is in neither segment any more is left where it is.
Recipients already unsubscribed in MailUp stay unsubscribed (the import never
sends ConfirmEmail).

Dry run by default: without --apply nothing is written to MailUp.

Configuration (environment or .env file):
  MAILUP_CLIENT_ID, MAILUP_CLIENT_SECRET   API keys (Developer's corner)
  MAILUP_USERNAME, MAILUP_PASSWORD          MailUp user (password grant)
  MAILUP_LIST_ID                            destination list id
  MAILUP_GROUP_CLIENTI, MAILUP_GROUP_PROSPECT   optional group names

The output never shows email addresses or names, only counts.
"""

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from ydea_clienti import load_env_file, log

TOKEN_URL = os.environ.get("MAILUP_TOKEN_URL", "https://services.mailup.com/Authorization/OAuth/Token")
CONSOLE_URL = os.environ.get("MAILUP_CONSOLE_URL", "https://services.mailup.com/API/v1.1/Rest/ConsoleService.svc")
DEFAULT_GROUPS = {"clienti": "Ydea - Clienti", "prospect": "Ydea - Prospect"}
SEGMENT_GROUP = {"cliente": "clienti", "prospect": "prospect"}
# A recipient found in the group on the left is removed from it when Ydea
# now puts it in the group on the right.
MOVES = (("prospect", "clienti"), ("clienti", "prospect"))
REMOVE_PAUSE = 0.25  # MailUp allows 5 calls per second per method

# MailUp dynamic fields matched by their description (case-insensitive).
FIELD_ALIASES = {
    "nome": ("nome", "name", "first name", "firstname"),
    "cognome": ("cognome", "last name", "lastname", "surname"),
    "azienda": ("azienda", "company", "ragione sociale"),
}

RETRY_STATUS = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = 5


class MailUpError(Exception):
    pass


class MailUpClient:
    def __init__(self, client_id, client_secret, username, password, timeout=60):
        self.basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
        self.username = username
        self.password = password
        self.timeout = timeout
        self.token = None

    def login(self):
        data = urllib.parse.urlencode({
            "grant_type": "password",
            "username": self.username,
            "password": self.password,
        }).encode()
        request = urllib.request.Request(TOKEN_URL, data=data, method="POST", headers={
            "Authorization": "Basic " + self.basic,
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        })
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = json.loads(response.read())
        except urllib.error.HTTPError as err:
            raise MailUpError(f"login failed: HTTP {err.code} (check client id/secret, username, password)") from err
        except urllib.error.URLError as err:
            raise MailUpError(f"login failed: {err.reason}") from err
        if not body.get("access_token"):
            raise MailUpError("login succeeded but the response carries no access_token")
        self.token = body["access_token"]

    def _send(self, method, path, params=None, body=None):
        url = CONSOLE_URL + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Accept": "application/json", "Authorization": "Bearer " + self.token}
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            raw = response.read()
            return json.loads(raw) if raw else None

    def call(self, method, path, params=None, body=None):
        """One re-login on 401; retry with backoff on 429, 5xx (including
        "Another import is running") and network errors."""
        delay = 3
        relogged = False
        attempt = 0
        while True:
            attempt += 1
            try:
                return self._send(method, path, params, body)
            except urllib.error.HTTPError as err:
                detail = err.read()[:300].decode(errors="replace")
                if err.code == 401 and not relogged:
                    relogged = True
                    self.login()
                    continue
                if err.code in RETRY_STATUS and attempt < MAX_ATTEMPTS:
                    log(f"  {method} {path}: HTTP {err.code}, retry in {delay} s")
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise MailUpError(f"{method} {path}: HTTP {err.code} {detail}") from err
            except urllib.error.URLError as err:
                if attempt < MAX_ATTEMPTS:
                    log(f"  {method} {path}: {err.reason}, retry in {delay} s")
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise MailUpError(f"{method} {path}: {err.reason}") from err

    def collection(self, path):
        """Read every page of a MailUp collection (Items, PageNumber from 0)."""
        items, page = [], 0
        while True:
            body = self.call("GET", path, params={"pageSize": 100, "pageNumber": page}) or {}
            batch = body.get("Items") or []
            items.extend(batch)
            total = body.get("TotalElementsCount", len(items))
            if not batch or len(items) >= total:
                return items
            page += 1


def contact_values(contact, company_name=""):
    first = (contact.get("nome") or "").strip()
    last = (contact.get("cognome") or "").strip()
    return {"name": " ".join(p for p in (first, last) if p),
            "nome": first, "cognome": last, "azienda": company_name}


def build_recipients(document):
    """Return ({"clienti": {email: values}, "prospect": {...}}, stats).
    The first record of each email wins; an email in both segments stays
    in clienti only."""
    groups = {"clienti": {}, "prospect": {}}
    stats = {"duplicates": 0, "both": 0, "skipped_companies": 0,
             "skipped_emails": 0, "orphans": 0, "classified": 0}

    def add(group, email, values):
        email = (email or "").strip().lower()
        if not email:
            return
        if email in groups[group]:
            stats["duplicates"] += 1
            return
        groups[group][email] = values

    for company in document.get("anagrafiche") or []:
        emails = [company.get("email")] + [c.get("email") for c in company.get("contatti") or []]
        emails = [e for e in emails if (e or "").strip()]
        if "segmento" in company:
            stats["classified"] += 1
        group = SEGMENT_GROUP.get(company.get("segmento"))
        if not group:
            stats["skipped_companies"] += 1
            stats["skipped_emails"] += len(emails)
            continue
        name = (company.get("ragioneSociale") or "").strip()
        add(group, company.get("email"), {"name": name, "azienda": name})
        for contact in company.get("contatti") or []:
            add(group, contact.get("email"), contact_values(contact, name))
    stats["orphans"] = sum(1 for c in document.get("contattiSenzaAnagrafica") or []
                           if (c.get("email") or "").strip())

    both = set(groups["clienti"]) & set(groups["prospect"])
    for email in both:
        del groups["prospect"][email]
    stats["both"] = len(both)
    return groups, stats


def to_mailup(email, values, field_ids):
    """MailUp ConsoleRecipientItem. Empty values are left out so that an
    import never blanks a field already filled in MailUp."""
    fields = [
        {"Id": field_ids[key], "Value": values[key]}
        for key in ("nome", "cognome", "azienda")
        if key in field_ids and values.get(key)
    ]
    item = {"Email": email, "Fields": fields}
    if values.get("name"):
        item["Name"] = values["name"]
    return item


def resolve_fields(client):
    available = client.collection("/Console/Recipient/DynamicFields")
    by_description = {(f.get("Description") or "").strip().lower(): f.get("Id") for f in available}
    ids = {}
    for key, aliases in FIELD_ALIASES.items():
        for alias in aliases:
            if alias in by_description:
                ids[key] = by_description[alias]
                break
        else:
            log(f"MailUp field for '{key}' not found: it will not be filled")
    return ids


def resolve_groups(client, list_id, names, create):
    existing = {(g.get("Name") or "").strip(): g.get("idGroup")
                for g in client.collection(f"/Console/List/{list_id}/Groups")}
    ids = {}
    for key, name in names.items():
        if name in existing:
            ids[key] = existing[name]
        elif create:
            group = client.call("POST", f"/Console/List/{list_id}/Group", body={
                "Name": name, "Notes": "Synchronized from Ydea", "Deletable": True,
            })
            ids[key] = group["idGroup"]
            log(f"group created: {name}")
        else:
            raise MailUpError(f"group '{name}' not found in list {list_id} (use --create-groups)")
    return ids


def group_members(client, group_id):
    """{lowercase email: recipient id} of the recipients in a group."""
    members = {}
    for item in client.collection(f"/Console/Group/{group_id}/Recipients"):
        email = (item.get("Email") or "").strip().lower()
        recipient_id = item.get("idRecipient") or item.get("IdRecipient")
        if email and recipient_id:
            members[email] = recipient_id
    return members


def plan_moves(client, group_ids, recipients):
    """Recipients to take out of a group because Ydea moved them to the
    other one, and how many members are in neither segment any more."""
    members = {key: group_members(client, gid) for key, gid in group_ids.items()}
    removals = {}
    for old, new in MOVES:
        removals[old] = {email: rid for email, rid in members[old].items() if email in recipients[new]}
    every = set(recipients["clienti"]) | set(recipients["prospect"])
    stale = {key: sum(1 for email in members[key] if email not in every) for key in members}
    return removals, stale


def remove_from_group(client, group_id, recipient_ids):
    """Remove from the group only: the list subscription is not touched."""
    for recipient_id in recipient_ids:
        client.call("DELETE", f"/Console/Group/{group_id}/Unsubscribe/{recipient_id}")
        time.sleep(REMOVE_PAUSE)


def wait_import(client, import_id, poll):
    while True:
        status = client.call("GET", f"/Console/Import/{import_id}") or {}
        if status.get("Completed"):
            return status
        time.sleep(poll)


def import_group(client, group_id, items, batch_size, poll):
    totals = {"CreatedRecipients": 0, "UpdatedRecipients": 0, "NotValidRecipients": 0}
    for start in range(0, len(items), batch_size):
        batch = items[start:start + batch_size]
        import_id = client.call("POST", f"/Console/Group/{group_id}/Recipients", body=batch)
        # MailUp runs one import at a time: wait before sending the next batch.
        status = wait_import(client, import_id, poll)
        for key in totals:
            totals[key] += int(status.get(key) or 0)
        log(f"  batch {start // batch_size + 1}: {len(batch)} sent, "
            f"{status.get('CreatedRecipients', 0)} created, {status.get('UpdatedRecipients', 0)} updated, "
            f"{status.get('NotValidRecipients', 0)} not valid")
    return totals


def parse_args():
    script_dir = os.path.dirname(os.path.abspath(__file__))
    parser = argparse.ArgumentParser(description="Import the Ydea customer emails into MailUp groups.")
    parser.add_argument("--input", default="ydea-clienti.json",
                        help="JSON written by ydea_clienti.py --format json (default: ydea-clienti.json)")
    parser.add_argument("--apply", action="store_true",
                        help="write to MailUp; without it the script only reports what it would do")
    parser.add_argument("--create-groups", action="store_true",
                        help="create the groups if missing (only with --apply)")
    parser.add_argument("--batch-size", type=int, default=500, help="recipients per import (default: 500)")
    parser.add_argument("--poll", type=float, default=5, help="seconds between import status checks (default: 5)")
    parser.add_argument("--env-file", default=os.path.join(script_dir, ".env"),
                        help="env file (default: .env next to the script)")
    return parser.parse_args()


def main():
    args = parse_args()
    load_env_file(args.env_file)

    try:
        with open(args.input, encoding="utf-8") as handle:
            document = json.load(handle)
    except (OSError, json.JSONDecodeError) as err:
        log(f"cannot read {args.input}: {err}")
        return 2

    agents = document.get("filtroAgenti")
    log(f"{args.input}: sales agents {', '.join(agents) if agents else 'all (no filter)'}")
    recipients, stats = build_recipients(document)
    if document.get("anagrafiche") and not stats["classified"]:
        log(f"{args.input} has no segments: run ydea_clienti.py --format json without --no-classify")
        return 2
    names = {key: os.environ.get(f"MAILUP_GROUP_{key.upper()}", default)
             for key, default in DEFAULT_GROUPS.items()}
    for key in DEFAULT_GROUPS:
        log(f"{names[key]}: {len(recipients[key])} unique emails")
    log(f"emails in both segments, kept in {names['clienti']} only: {stats['both']}")
    log(f"duplicates skipped: {stats['duplicates']}")
    log(f"not imported: {stats['skipped_emails']} emails of {stats['skipped_companies']} companies "
        f"to check or unknown to Ydea, {stats['orphans']} contacts without a company")

    config = {k: os.environ.get(k) for k in (
        "MAILUP_CLIENT_ID", "MAILUP_CLIENT_SECRET", "MAILUP_USERNAME", "MAILUP_PASSWORD", "MAILUP_LIST_ID")}
    missing = [k for k, v in config.items() if not v]
    if missing:
        if args.apply:
            log(f"missing configuration: {', '.join(missing)}")
            return 2
        log(f"dry run: MailUp not contacted (missing {', '.join(missing)})")
        return 0

    client = MailUpClient(config["MAILUP_CLIENT_ID"], config["MAILUP_CLIENT_SECRET"],
                          config["MAILUP_USERNAME"], config["MAILUP_PASSWORD"])
    list_id = config["MAILUP_LIST_ID"]
    try:
        client.login()
        field_ids = resolve_fields(client)
        log(f"MailUp fields used: {', '.join(sorted(field_ids)) or 'none'}")
        if not args.apply:
            existing = {(g.get("Name") or "").strip(): g.get("idGroup")
                        for g in client.collection(f"/Console/List/{list_id}/Groups")}
            for name in names.values():
                log(f"group '{name}': {'found' if name in existing else 'missing (needs --create-groups)'}")
            if all(name in existing for name in names.values()):
                group_ids = {key: existing[name] for key, name in names.items()}
                report_moves(*plan_moves(client, group_ids, recipients), names, "would be removed")
            log("dry run: nothing written to MailUp (add --apply)")
            return 0

        group_ids = resolve_groups(client, list_id, names, args.create_groups)
        for key in DEFAULT_GROUPS:
            items = [to_mailup(email, values, field_ids) for email, values in recipients[key].items()]
            log(f"{names[key]}: importing {len(items)}")
            totals = import_group(client, group_ids[key], items, args.batch_size, args.poll)
            log(f"{names[key]}: {totals['CreatedRecipients']} created, "
                f"{totals['UpdatedRecipients']} updated, {totals['NotValidRecipients']} not valid")
        removals, stale = plan_moves(client, group_ids, recipients)
        for key, found in removals.items():
            remove_from_group(client, group_ids[key], found.values())
        report_moves(removals, stale, names, "removed")
    except MailUpError as err:
        log(f"error: {err}")
        return 1
    return 0


def report_moves(removals, stale, names, verb):
    for old, new in MOVES:
        log(f"{names[old]}: {len(removals[old])} recipients moved to {names[new]}, {verb} from {names[old]}")
    for key, count in stale.items():
        if count:
            log(f"{names[key]}: {count} recipients in neither segment any more, left in the group")


if __name__ == "__main__":
    sys.exit(main())
