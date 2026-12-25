import datetime
import json
import os
import sys
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lambda"))

import dns.exception
import dns.message
from botocore.exceptions import ClientError

import resolver
import submitter


def record(day="2026-01-01", address="192.0.2.1"):
    return {
        "pk": {"S": "DNS#"},
        "sk": {"S": "DNS#example.com"},
        "ran": {"S": day},
        "a": {"L": [{"S": address}]},
        "aaa": {"L": []},
        "mx": {"L": []},
    }


class SubmitterTests(unittest.TestCase):
    def test_normalizes_and_deduplicates_before_batch_read(self):
        today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
        client = Mock()
        client.batch_get_item.return_value = {"Responses": {"nslookup": [record(today)]}}
        sqs = Mock()
        sqs.send_message_batch.return_value = {}
        with patch.dict(os.environ, {"TABLE_NAME": "nslookup", "QUEUE_URL": "queue"}), \
             patch.object(submitter, "dynamodb", client), patch.object(submitter, "sqs", sqs):
            result = submitter.handler({"domains": ["EXAMPLE.COM.", "example.com", "new.example"]}, None)
        self.assertEqual(result, {"queued": ["new.example"], "current": ["example.com"]})
        keys = client.batch_get_item.call_args.kwargs["RequestItems"]["nslookup"]["Keys"]
        self.assertEqual(keys, [
            {"pk": {"S": "DNS#"}, "sk": {"S": "DNS#example.com"}},
            {"pk": {"S": "DNS#"}, "sk": {"S": "DNS#new.example"}},
        ])
        body = json.loads(sqs.send_message_batch.call_args.kwargs["Entries"][0]["MessageBody"])
        self.assertIsNone(body["record"])

    def test_retries_unprocessed_keys(self):
        pending = {"nslookup": {"Keys": [
            {"pk": {"S": "DNS#"}, "sk": {"S": "DNS#example.com"}}
        ]}}
        client = Mock()
        client.batch_get_item.side_effect = [
            {"UnprocessedKeys": pending},
            {"Responses": {"nslookup": [record()]}, "UnprocessedKeys": {}},
        ]
        with patch.dict(os.environ, {"TABLE_NAME": "nslookup"}), \
             patch.object(submitter, "dynamodb", client), patch.object(submitter.time, "sleep"):
            self.assertEqual(submitter.get_records(["example.com"])["DNS#example.com"], record())
        self.assertEqual(client.batch_get_item.call_count, 2)

    def test_invalid_input_and_failed_send_are_not_silent(self):
        for value in ("bad/name", "-invalid.example", "", "a..example"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                submitter.normalize_domain(value)
        client = Mock()
        client.send_message_batch.return_value = {"Failed": [{"Id": "0", "Message": "failure"}]}
        with patch.dict(os.environ, {"QUEUE_URL": "queue"}), patch.object(submitter, "sqs", client):
            with self.assertRaises(RuntimeError):
                submitter.send_messages([{"domain": "example.com"}])


class ResolverTests(unittest.TestCase):
    def test_new_record_uses_shared_partition_key_and_domain_sort_key(self):
        client = Mock()
        with patch.dict(os.environ, {"TABLE_NAME": "nslookup", "HISTORY_TABLE_NAME": "history"}), \
             patch.object(resolver, "dynamodb", client):
            resolver.save("example.com", None, {"a": [], "aaa": [], "mx": []}, "2026-01-01")
        item = client.put_item.call_args.kwargs["Item"]
        self.assertEqual(item["pk"]["S"], "DNS#")
        self.assertEqual(item["sk"]["S"], "DNS#example.com")

    def test_quad9_uses_dnspython_native_doh(self):
        client = Mock()
        client.resolve.return_value = []
        with patch.object(resolver.dns.resolver, "Resolver", return_value=client):
            self.assertEqual(resolver.resolve("example.com", resolver.QUAD9), {"a": [], "aaa": [], "mx": []})
        self.assertEqual(client.nameservers, [resolver.QUAD9])
        self.assertEqual(client.resolve.call_count, 3)

    def test_changed_record_is_saved_atomically_with_dated_previous_record(self):
        client = Mock()
        with patch.dict(os.environ, {"TABLE_NAME": "nslookup", "HISTORY_TABLE_NAME": "history"}), \
             patch.object(resolver, "dynamodb", client):
            resolver.save("example.com", record(), {"a": ["192.0.2.2"], "aaa": [], "mx": []}, "2026-01-02")
        transaction = client.transact_write_items.call_args.kwargs["TransactItems"]
        self.assertEqual(transaction[0]["Put"]["Item"]["pk"]["S"], "DNS#")
        self.assertEqual(transaction[0]["Put"]["Item"]["sk"]["S"], "DNS#example.com")
        self.assertEqual(transaction[1]["Put"]["Item"]["pk"]["S"], "DNS#")
        self.assertEqual(transaction[1]["Put"]["Item"]["sk"]["S"], "DNS#example.com#2026#01#01")
        self.assertEqual(transaction[1]["Put"]["Item"]["ran"]["S"], "2026-01-01")
        self.assertEqual(transaction[0]["Put"]["Item"]["a"]["L"][0]["S"], "192.0.2.2")

    def test_unchanged_record_updates_only_current(self):
        client = Mock()
        with patch.dict(os.environ, {"TABLE_NAME": "nslookup", "HISTORY_TABLE_NAME": "history"}), \
             patch.object(resolver, "dynamodb", client):
            resolver.save("example.com", record(), {"a": ["192.0.2.1"], "aaa": [], "mx": []}, "2026-01-02")
        client.put_item.assert_called_once()
        self.assertEqual(client.put_item.call_args.kwargs["Item"]["pk"]["S"], "DNS#")
        self.assertEqual(client.put_item.call_args.kwargs["Item"]["sk"]["S"], "DNS#example.com")
        client.transact_write_items.assert_not_called()

    def test_conflicting_update_already_completed_is_not_rewritten(self):
        client = Mock()
        client.put_item.side_effect = ClientError(
            {"Error": {"Code": "ConditionalCheckFailedException", "Message": "conflict"}}, "PutItem"
        )
        client.get_item.return_value = {"Item": record("2026-01-02")}
        with patch.dict(os.environ, {"TABLE_NAME": "nslookup", "HISTORY_TABLE_NAME": "history"}), \
             patch.object(resolver, "dynamodb", client):
            resolver.save("example.com", record(), {"a": ["192.0.2.1"], "aaa": [], "mx": []}, "2026-01-02")
        client.put_item.assert_called_once()
        client.get_item.assert_called_once()
        self.assertEqual(
            client.get_item.call_args.kwargs["Key"],
            {"pk": {"S": "DNS#"}, "sk": {"S": "DNS#example.com"}},
        )

    def test_partial_batch_failure_and_retry_provider(self):
        messages = [
            {"messageId": "ok", "body": json.dumps({"domain": "example.com", "record": None, "provider": 0})},
            {"messageId": "bad", "body": json.dumps({"domain": "bad.example", "record": None, "provider": 0}),
             "attributes": {"ApproximateReceiveCount": "2"}},
        ]
        with patch.object(resolver, "resolve", side_effect=[{"a": [], "aaa": [], "mx": []}, RuntimeError("DNS")]) as lookup, \
             patch.object(resolver, "save"):
            result = resolver.handler({"Records": messages}, None)
        self.assertEqual(result, {"batchItemFailures": [{"itemIdentifier": "bad"}]})
        self.assertEqual(lookup.call_args_list[1].args[1], resolver.PROVIDERS[1])

    def test_doh_rejects_mismatched_response(self):
        query = dns.message.make_query("example.com", "A")
        other = dns.message.make_response(dns.message.make_query("other.example", "A"))
        response = Mock()
        response.headers.get_content_type.return_value = "application/dns-message"
        response.read.return_value = other.to_wire()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        with patch.object(resolver, "urlopen", return_value=response):
            with self.assertRaises(dns.query.BadResponse):
                resolver.HTTPSNameserver(resolver.PROVIDERS[0]).query(query, 3, None, 0, False)


if __name__ == "__main__":
    unittest.main()
