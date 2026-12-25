import datetime
import json
import logging
import os
from urllib.parse import urlparse
from urllib.request import Request, urlopen

import boto3
import dns.exception
import dns.message
import dns.nameserver
import dns.query
import dns.resolver
from botocore.exceptions import ClientError

from providers import PROVIDERS, QUAD9

logger = logging.getLogger()
logger.setLevel(logging.INFO)
dynamodb = boto3.client("dynamodb")


class HTTPSNameserver(dns.nameserver.Nameserver):
    def __init__(self, url):
        self.url = url

    def __str__(self):
        return self.url

    def kind(self):
        return "DoH"

    def is_always_max_size(self):
        return True

    def answer_nameserver(self):
        return self.url

    def answer_port(self):
        return urlparse(self.url).port or 443

    def query(
        self, request, timeout, source, source_port, max_size,
        one_rr_per_rrset=False, ignore_trailing=False,
    ):
        http_request = Request(
            self.url,
            data=request.to_wire(),
            headers={"Accept": "application/dns-message", "Content-Type": "application/dns-message"},
            method="POST",
        )
        with urlopen(http_request, timeout=timeout) as response:
            if response.headers.get_content_type() != "application/dns-message":
                raise dns.exception.FormError("Unexpected DoH response content type")
            wire = response.read(65536)
        if len(wire) > 65535:
            raise dns.exception.FormError("DoH response exceeds the DNS message size limit")
        result = dns.message.from_wire(
            wire, one_rr_per_rrset=one_rr_per_rrset,
            ignore_trailing=ignore_trailing, raise_on_truncation=True,
        )
        if not request.is_response(result):
            raise dns.query.BadResponse
        return result


def resolve(domain, provider):
    resolver = dns.resolver.Resolver(configure=False)
    resolver.nameservers = [provider if provider == QUAD9 else HTTPSNameserver(provider)]
    resolver.timeout = 3
    resolver.lifetime = 5
    result = {}
    for key, record_type in (("a", "A"), ("aaa", "AAAA"), ("mx", "MX")):
        try:
            answers = resolver.resolve(domain, record_type, search=False)
            result[key] = sorted(
                f"{answer.preference} {str(answer.exchange).lower()}"
                if record_type == "MX" else answer.to_text().lower()
                for answer in answers
            )
        except (dns.resolver.NoAnswer, dns.resolver.NXDOMAIN):
            result[key] = []
    return result


def list_value(values):
    return {"L": [{"S": value} for value in values]}


def save(domain, old, result, today):
    table = os.environ["TABLE_NAME"]
    history = os.environ["HISTORY_TABLE_NAME"]
    pk = {"S": "DNS#"}
    sk = {"S": f"DNS#{domain}"}
    for _ in range(3):
        if old and old["ran"]["S"] >= today:
            return
        item = dict(old or {"pk": pk, "sk": sk})
        item.update({"ran": {"S": today}, **{
            key: list_value(result[key]) for key in ("a", "aaa", "mx")
        }})
        if old:
            condition = "#ran = :ran AND #a = :a AND #aaa = :aaa AND #mx = :mx"
            names = {"#ran": "ran", "#a": "a", "#aaa": "aaa", "#mx": "mx"}
            values = {f":{key}": old[key] for key in ("ran", "a", "aaa", "mx")}
        else:
            condition = "attribute_not_exists(pk)"
            names, values = None, None
        put = {"TableName": table, "Item": item, "ConditionExpression": condition}
        if names:
            put["ExpressionAttributeNames"] = names
            put["ExpressionAttributeValues"] = values
        changed = old and any(old[key] != item[key] for key in ("a", "aaa", "mx"))
        try:
            if changed:
                date = old["ran"]["S"].split("-")
                if len(date) != 3:
                    raise ValueError("Invalid date in previous record")
                previous = dict(old)
                previous["sk"] = {"S": f"DNS#{domain}#{'#'.join(date)}"}
                dynamodb.transact_write_items(TransactItems=[
                    {"Put": put},
                    {"Put": {"TableName": history, "Item": previous}},
                ])
            else:
                dynamodb.put_item(**put)
            return
        except ClientError as error:
            code = error.response["Error"]["Code"]
            if code not in ("ConditionalCheckFailedException", "TransactionCanceledException"):
                raise
            if code == "TransactionCanceledException":
                reasons = error.response.get("CancellationReasons", [])
                if not reasons or reasons[0].get("Code") != "ConditionalCheckFailed":
                    raise
            old = dynamodb.get_item(
                TableName=table, Key={"pk": pk, "sk": sk}, ConsistentRead=True
            ).get("Item")
    raise RuntimeError(f"Could not update {domain} after concurrent changes")


def handler(event, context):
    failures = []
    for message in event["Records"]:
        try:
            body = json.loads(message["body"])
            attempts = int(message.get("attributes", {}).get("ApproximateReceiveCount", "1"))
            provider = PROVIDERS[(body["provider"] + attempts - 1) % len(PROVIDERS)]
            today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
            old = body["record"]
            if old and old["ran"]["S"] >= today:
                continue
            result = resolve(body["domain"], provider)
            save(body["domain"], old, result, today)
        except Exception:
            logger.exception("Failed to process SQS message %s", message["messageId"])
            failures.append({"itemIdentifier": message["messageId"]})
    return {"batchItemFailures": failures}
