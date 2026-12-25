import datetime
import itertools
import json
import logging
import os
import random
import re
import time

import boto3

from providers import PROVIDERS

logger = logging.getLogger()
logger.setLevel(logging.INFO)
dynamodb = boto3.client("dynamodb")
sqs = boto3.client("sqs")
LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
MAX_MESSAGE_SIZE = 1048576


def normalize_domain(value):
    if not isinstance(value, str):
        raise ValueError("Each domain must be a string")
    try:
        domain = value.rstrip(".").encode("idna").decode("ascii").lower()
    except UnicodeError as error:
        raise ValueError(f"Invalid domain: {value!r}") from error
    labels = domain.split(".")
    if len(domain) > 253 or not all(LABEL.fullmatch(label) for label in labels):
        raise ValueError(f"Invalid domain: {value!r}")
    return domain


def get_records(domains):
    table = os.environ["TABLE_NAME"]
    keys = [{"pk": {"S": "DNS#"}, "sk": {"S": f"DNS#{domain}"}} for domain in domains]
    request = {table: {"Keys": keys}}
    records = {}
    for attempt in range(8):
        response = dynamodb.batch_get_item(RequestItems=request)
        records.update({item["sk"]["S"]: item for item in response.get("Responses", {}).get(table, [])})
        request = response.get("UnprocessedKeys", {})
        if not request:
            return records
        time.sleep(min(0.05 * 2 ** attempt, 2))
    raise RuntimeError(f"DynamoDB did not process {len(request[table]['Keys'])} keys")


def send_messages(messages):
    queue_url = os.environ["QUEUE_URL"]
    batch = []
    size = 0

    def send(entries):
        response = sqs.send_message_batch(QueueUrl=queue_url, Entries=entries)
        if response.get("Failed"):
            raise RuntimeError(f"SQS rejected messages: {response['Failed']}")

    for message in messages:
        body = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        body_size = len(body.encode("utf-8"))
        if body_size > MAX_MESSAGE_SIZE:
            raise ValueError("Serialized DynamoDB record exceeds the SQS message limit")
        if batch and (len(batch) == 10 or size + body_size > MAX_MESSAGE_SIZE):
            send(batch)
            batch, size = [], 0
        batch.append({"Id": str(len(batch)), "MessageBody": body})
        size += body_size
    if batch:
        send(batch)


def handler(event, context):
    if not isinstance(event, dict) or not isinstance(event.get("domains"), list):
        raise ValueError('Expected {"domains": ["example.com", ...]}')
    if not 1 <= len(event["domains"]) <= 100:
        raise ValueError("Supply between 1 and 100 domains")
    domains = list(dict.fromkeys(normalize_domain(domain) for domain in event["domains"]))
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    records = get_records(domains)
    providers = itertools.cycle(range(len(PROVIDERS)))
    for _ in range(random.randrange(len(PROVIDERS))):
        next(providers)
    queued, current = [], []
    for domain in domains:
        item = records.get(f"DNS#{domain}")
        if item and item["ran"]["S"] >= today:
            current.append(domain)
        else:
            queued.append({"domain": domain, "record": item, "provider": next(providers)})
    send_messages(queued)
    logger.info("Submitted %d domains; %d already current", len(queued), len(current))
    return {"queued": [message["domain"] for message in queued], "current": current}
