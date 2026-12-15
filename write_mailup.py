#!/usr/bin/env python3
"""Import the Ydea customer emails into MailUp.

Reads the JSON written by read_ydea.py and imports, into
one MailUp list, the emails of each company and of its contacts by segment:
  - segment "cliente"  into the group "Ydea - Clienti"
  - segment "prospect" into the group "Ydea - Prospect"
Companies "da verificare" and contacts without a company are not imported.
An email in both segments goes to Clienti only.

Group changes, all done by removing from a group, never by unsubscribing
from the list:
  - a recipient that moved from one segment to the other leaves the old group
  - a recipient that Ydea lists as out of scope (other sales agent, former
    customer "xx"/"xxx", company to check) leaves both groups, unless the same
    email is still imported. The JSON holds these emails as salted hashes.
  - a recipient unknown to Ydea (added by hand, company deleted, email
    changed) is left where it is and only counted
Before writing anything, the script stops if the removals from a group
exceed --max-removals percent of its members (at least 10 are always
allowed): a wrong agent filter must not empty the groups.
Recipients already unsubscribed in MailUp stay unsubscribed (the import never
sends ConfirmEmail).

Dry run by default: without --apply nothing is written to MailUp. A JSON
older than --max-age hours is refused, so a failed read of Ydea never leads
to a sync with stale data. sync_ydea_mailup.py runs both steps.

Configuration (environment or .env file):
  MAILUP_CLIENT_ID, MAILUP_CLIENT_SECRET   API keys (Developer's corner)
  MAILUP_USERNAME, MAILUP_PASSWORD          MailUp user (password grant)
  MAILUP_LIST_ID                            destination list id
  MAILUP_GROUP_CLIENTI, MAILUP_GROUP_PROSPECT   optional group names

The output never shows email addresses or names, only counts.
"""

import argparse
import base64
import datetime as dt
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from read_ydea import email_hash, load_env_file, log, mask_name, split_emails

TOKEN_URL = os.environ.get("MAILUP_TOKEN_URL", "https://services.mailup.com/Authorization/OAuth/Token")
CONSOLE_URL = os.environ.get("MAILUP_CONSOLE_URL", "https://services.mailup.com/API/v1.1/Rest/ConsoleService.svc")
# MailUp error for an import that is queued and not yet readable.
IMPORT_NOT_VISIBLE = "Cannot access to provided import"
DEFAULT_GROUPS = {"clienti": "Ydea - Clienti", "prospect": "Ydea - Prospect"}
SEGMENT_GROUP = {"cliente": "clienti", "prospect": "prospect"}
# A recipient found in the group on the left is removed from it when Ydea
# now puts it in the group on the right.
MOVES = (("prospect", "clienti"), ("clienti", "prospect"))
REMOVE_PAUSE = 0.25  # MailUp allows 5 calls per second per method
# MailUp can leave an import queued until the next import on the same list
# arrives, mostly when it is sent right after the previous one completes.
IMPORT_PAUSE = 15  # seconds between a completed import and the next one
RESEND_AFTER = 120  # seconds in queue before sending the same batch again
MAX_RESENDS = 3  # then only wait, until the timeout
MIN_REMOVALS_ALLOWED = 10  # always allowed per group, whatever --max-removals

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
        self.last_import_end = None  # time.monotonic() of the last completed import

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
            except (TimeoutError, ConnectionError, http.client.HTTPException) as err:
                # Raised after the request was sent: MailUp may have done it
                # already. Repeat reads and removals only, never a POST (a
                # second import or a duplicate group).
                if method in ("GET", "DELETE") and attempt < MAX_ATTEMPTS:
                    log(f"  {method} {path}: {err!r}, retry in {delay} s")
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise MailUpError(f"{method} {path}: {err!r}") from err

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

    def add(group, field, values):
        for email in split_emails(field):
            if email in groups[group]:
                stats["duplicates"] += 1
                continue
            groups[group][email] = values

    for company in document.get("anagrafiche") or []:
        fields = [company.get("email")] + [c.get("email") for c in company.get("contatti") or []]
        emails = [e for field in fields for e in split_emails(field)]
        if "segmento" in company:
            stats["classified"] += 1
        group = SEGMENT_GROUP.get(company.get("segmento"))
        if not group:
            stats["skipped_companies"] += 1
            # read_ydea.py leaves out the emails it does not import
            stats["skipped_emails"] += company.get("emailNonImportate", len(emails))
            continue
        name = (company.get("ragioneSociale") or "").strip()
        add(group, company.get("email"), {"name": name, "azienda": name})
        for contact in company.get("contatti") or []:
            add(group, contact.get("email"), contact_values(contact, name))
    orphans = document.get("contattiSenzaAnagrafica") or 0
    # a list in a JSON written before read_ydea.py kept only the number
    stats["orphans"] = orphans if isinstance(orphans, int) else sum(
        1 for c in orphans if (c.get("email") or "").strip())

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


def load_out_of_scope(document):
    """(salt, set of hashes) of the out-of-scope emails, or None if the JSON
    has none (partial run, or written by an older version)."""
    section = document.get("fuoriPerimetro")
    if not isinstance(section, dict) or not section.get("sale"):
        return None
    return section["sale"], set(section.get("sha256") or [])


def plan_removals(client, group_ids, recipients, out_of_scope):
    """What to take out of each group, from its current members:
    moves[old]   {email: id} now in the other segment
    leaving[key] {email: id} out of scope for Ydea and not imported
    unknown[key] count of members unknown to Ydea, left in the group
    sizes[key]   members of the group"""
    members = {key: group_members(client, gid) for key, gid in group_ids.items()}
    moves = {old: {e: rid for e, rid in members[old].items() if e in recipients[new]}
             for old, new in MOVES}
    every = set(recipients["clienti"]) | set(recipients["prospect"])
    salt, hashes = out_of_scope or ("", set())
    leaving, unknown = {}, {}
    for key, found in members.items():
        gone = {e: rid for e, rid in found.items() if e not in every}
        leaving[key] = {e: rid for e, rid in gone.items() if out_of_scope and email_hash(salt, e) in hashes}
        unknown[key] = len(gone) - len(leaving[key])
    sizes = {key: len(found) for key, found in members.items()}
    return {"moves": moves, "leaving": leaving, "unknown": unknown, "sizes": sizes}


def over_limit(plan, max_percent):
    """Groups whose removals exceed the allowed share of their members."""
    over = []
    for key, size in plan["sizes"].items():
        count = len(plan["leaving"][key]) + len(plan["moves"].get(key, {}))
        if count > max(MIN_REMOVALS_ALLOWED, size * max_percent / 100):
            over.append((key, count, size))
    return over


def remove_from_group(client, group_id, recipient_ids):
    """Remove from the group only: the list subscription is not touched."""
    for recipient_id in recipient_ids:
        client.call("DELETE", f"/Console/Group/{group_id}/Unsubscribe/{recipient_id}")
        time.sleep(REMOVE_PAUSE)


def import_status(client, import_id):
    """The import status; empty while MailUp cannot show the import yet."""
    try:
        return client.call("GET", f"/Console/Import/{import_id}") or {}
    except MailUpError as err:
        # A queued import can answer HTTP 400 "Cannot access to provided
        # import" for a few minutes: that counts as not completed yet.
        if IMPORT_NOT_VISIBLE not in str(err):
            raise
        return {}


def post_import(client, group_id, batch):
    """Send one import, IMPORT_PAUSE seconds after the last completed one."""
    if client.last_import_end is not None:
        delay = IMPORT_PAUSE - (time.monotonic() - client.last_import_end)
        if delay > 0:
            time.sleep(delay)
    return client.call("POST", f"/Console/Group/{group_id}/Recipients", body=batch)


def wait_import(client, import_id, poll, timeout, resend=None):
    """Wait for an import to complete and return its status. If it is still
    queued after RESEND_AFTER seconds, `resend` sends the same batch again
    (at most MAX_RESENDS times):
    the new import makes MailUp start the queued one, and imports the same
    recipients, so it changes nothing. Every import sent must complete.
    Give up after `timeout` seconds."""
    start = time.monotonic()
    deadline = start + timeout
    next_resend = start + RESEND_AFTER
    pending = [import_id]
    status = None
    resends = 0
    while True:
        for pending_id in list(pending):
            current = import_status(client, pending_id)
            if current.get("Completed"):
                pending.remove(pending_id)
                if pending_id == import_id:
                    status = current
        if not pending:
            client.last_import_end = time.monotonic()
            return status
        now = time.monotonic()
        if now >= deadline:
            raise MailUpError(f"import {', '.join(map(str, pending))} not completed after {timeout / 60:g} minutes; "
                              "nobody was removed from the groups, run again later")
        if resend and resends < MAX_RESENDS and now >= next_resend:
            new_id = resend()
            resends += 1
            log(f"  import {', '.join(map(str, pending))} still queued after {(now - start) / 60:.0f} minutes: "
                f"same batch sent again as import {new_id}")
            pending.append(new_id)
            next_resend = now + RESEND_AFTER
        time.sleep(poll)


def import_group(client, group_id, items, batch_size, poll, timeout):
    totals = {"CreatedRecipients": 0, "UpdatedRecipients": 0, "NotValidRecipients": 0}
    for start in range(0, len(items), batch_size):
        batch = items[start:start + batch_size]
        import_id = post_import(client, group_id, batch)
        # MailUp runs one import at a time: wait before sending the next batch.
        resend = lambda: client.call("POST", f"/Console/Group/{group_id}/Recipients", body=batch)
        status = wait_import(client, import_id, poll, timeout, resend)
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
                        help="JSON written by read_ydea.py (default: ydea-clienti.json)")
    parser.add_argument("--max-age", type=float, default=12, metavar="HOURS",
                        help="refuse a JSON generated more than this many hours ago (default: 12)")
    parser.add_argument("--apply", action="store_true",
                        help="write to MailUp; without it the script only reports what it would do")
    parser.add_argument("--create-groups", action="store_true",
                        help="create the groups if missing (only with --apply)")
    parser.add_argument("--batch-size", type=int, default=500, help="recipients per import (default: 500)")
    parser.add_argument("--poll", type=float, default=5, help="seconds between import status checks (default: 5)")
    parser.add_argument("--import-timeout", type=float, default=30, metavar="MINUTES",
                        help="stop if an import is not completed within this time (default: 30)")
    parser.add_argument("--max-removals", type=float, default=10, metavar="PERCENT",
                        help="stop before writing if the removals from a group exceed this share "
                             f"of its members; {MIN_REMOVALS_ALLOWED} are always allowed (default: 10)")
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

    try:
        generated = dt.datetime.fromisoformat(document["generato"])
        age = (dt.datetime.now(dt.timezone.utc) - generated).total_seconds() / 3600
    except (KeyError, TypeError, ValueError):
        log(f"{args.input}: no valid generation time ('generato'): run read_ydea.py again")
        return 2
    if age > args.max_age:
        log(f"{args.input} was generated {age:.1f} hours ago, more than --max-age {args.max_age:g}: "
            "run read_ydea.py again, or sync_ydea_mailup.py")
        return 2
    agents = document.get("filtroAgenti")
    log(f"{args.input}: sales agents {', '.join(map(mask_name, agents)) if agents else 'all (no filter)'}")
    out_of_scope = load_out_of_scope(document)
    if out_of_scope:
        log(f"out of scope for Ydea: {len(out_of_scope[1])} emails")
    else:
        log(f"{args.input} has no out-of-scope emails (partial run?): nobody leaves the groups")
    recipients, stats = build_recipients(document)
    if document.get("anagrafiche") and not stats["classified"]:
        log(f"{args.input} has no segments: run read_ydea.py without --no-classify")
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
                plan = plan_removals(client, group_ids, recipients, out_of_scope)
                report_removals(plan, names, "would be removed")
                if report_over_limit(plan, args.max_removals, names):
                    log("with --apply the script would stop before writing")
            log("dry run: nothing written to MailUp (add --apply)")
            return 0

        group_ids = resolve_groups(client, list_id, names, args.create_groups)
        # Planned before the import: the import never adds an out-of-scope
        # email, and recipient ids do not change.
        plan = plan_removals(client, group_ids, recipients, out_of_scope)
        if report_over_limit(plan, args.max_removals, names):
            log("stopped: nothing written to MailUp; check the agent filter, "
                "or raise --max-removals if the removals are expected")
            return 1
        for key in DEFAULT_GROUPS:
            items = [to_mailup(email, values, field_ids) for email, values in recipients[key].items()]
            log(f"{names[key]}: importing {len(items)}")
            totals = import_group(client, group_ids[key], items, args.batch_size, args.poll,
                                  args.import_timeout * 60)
            log(f"{names[key]}: {totals['CreatedRecipients']} created, "
                f"{totals['UpdatedRecipients']} updated, {totals['NotValidRecipients']} not valid")
        for key in DEFAULT_GROUPS:
            ids = set(plan["moves"].get(key, {}).values()) | set(plan["leaving"][key].values())
            remove_from_group(client, group_ids[key], sorted(ids))
        report_removals(plan, names, "removed")
    except MailUpError as err:
        log(f"error: {err}")
        return 1
    return 0


def report_removals(plan, names, verb):
    for old, new in MOVES:
        log(f"{names[old]}: {len(plan['moves'][old])} recipients moved to {names[new]}, "
            f"{verb} from {names[old]}")
    for key in DEFAULT_GROUPS:
        log(f"{names[key]}: {len(plan['leaving'][key])} recipients out of scope for Ydea, {verb}")
        if plan["unknown"][key]:
            log(f"{names[key]}: {plan['unknown'][key]} recipients unknown to Ydea, left in the group")


def report_over_limit(plan, max_percent, names):
    over = over_limit(plan, max_percent)
    for key, count, size in over:
        log(f"{names[key]}: {count} removals out of {size} members, over the limit "
            f"of {max_percent:g}% (at least {MIN_REMOVALS_ALLOWED})")
    return bool(over)


if __name__ == "__main__":
    sys.exit(main())
