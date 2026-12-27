# nslookup

`nslookup` collects A, AAAA, and MX records for requested domains using
DNS-over-HTTPS (DoH). Current results and previous results are stored in
regional DynamoDB global-table replicas. An application must submit domains;
this repository does **not** schedule daily lookups or discover domains.

## Architecture

The same processing resources run independently in `us-east-1` and
`us-west-2`. A caller chooses the region; any DNS failover or regional routing
is external to this project.

```mermaid
flowchart LR
    caller["Caller in agent, beta,<br/>or nslookup account"]
    providers["Six DoH providers"]

    subgraph region["One region: us-east-1 or us-west-2"]
        submitter["nslookup Lambda"]
        queue["SQS queue"]
        dlq["SQS DLQ"]
        resolver["resolver Lambda"]
        current["DynamoDB nslookup"]
        history["DynamoDB history"]

        submitter -->|"BatchGetItem"| current
        submitter -->|"missing or stale"| queue
        queue -->|"trigger"| resolver
        queue -->|"retries exhausted"| dlq
        resolver -->|"current result"| current
        resolver -->|"previous result, if changed"| history
    end

    caller -->|"invoke"| submitter
    resolver -->|"A, AAAA, MX"| providers
    current <-->|"asynchronous replication"| current_replica["nslookup replica<br/>in other region"]
    history <-->|"asynchronous replication"| history_replica["history replica<br/>in other region"]
```

`NslookupTables` manages both global tables from `us-east-1`.
`Nslookup-us-east-1` and `Nslookup-us-west-2` each create the regional
functions, queue, DLQ, and layer. Both functions use Python 3.15
on ARM64. The GitHub OIDC `NslookupStack` and CodeBuild `NslookupRunner`
stack are in `us-east-2`.

## Lookup flow

1. A caller invokes the regional `nslookup` Lambda with **1-100 domains**.
   The function validates them, converts them to lowercase IDNA without trailing
   dots, and removes duplicates.
2. `nslookup` uses `BatchGetItem` to read the current records. It never scans
   the table. A record whose `ran` date is today or later in UTC is returned as
   `current`; no lookup is queued for it.
3. Each missing or older domain is sent to the regional SQS queue. The message
   carries the domain, selected provider, and complete previous DynamoDB item
   if one exists. The queue accepts messages up to **1 MiB**; an oversized
   serialized message causes an error rather than being silently dropped.
4. SQS invokes the regional `resolver` Lambda. It queries A, AAAA, and MX via
   the chosen DoH provider and sorts the results before comparing them.
5. For a new domain, the resolver writes a current record. For an existing
   domain with unchanged results, it updates `ran`. If the results changed, it
   writes the previous record to `history` and the new record to `nslookup` in
   one transaction in the writing region.

`ran` is a UTC **calendar date**, not a timestamp: this is not a rolling
24-hour interval. The response from `nslookup` means the request was accepted,
not that DNS resolution has completed.

### Request and response

```json
{"domains":["example.com","example.org"]}
```

For example, if the first domain is already current:

```json
{"queued":["example.org"],"current":["example.com"]}
```

Use a one-element list for an ad-hoc domain. For an invocation in the
nslookup account:

```bash
aws lambda invoke --profile ns --region us-east-1 \
  --function-name nslookup --cli-binary-format raw-in-base64-out \
  --payload '{"domains":["example.com"]}' response.json
```

Read `response.json` for the Lambda response. A caller in another account
should invoke the regional function ARN and must have the permissions
described below.

## DoH providers

The active provider list is defined in [`lambda/providers.py`](lambda/providers.py):

| Provider | Endpoint |
| --- | --- |
| Cloudflare | `https://cloudflare-dns.com/dns-query` |
| Quad9 | `https://dns.quad9.net/dns-query` |
| Google | `https://dns.google/dns-query` |
| Control D | `https://freedns.controld.com/p0` |
| AdGuard | `https://unfiltered.adguard-dns.com/dns-query` |
| DNS.SB | `https://doh.dns.sb/dns-query` |

Within each submission, queued domains rotate through the list from a random
starting provider. This is not a globally synchronized round robin across
invocations or regions. A failed message advances to the next provider on each
retry. Providers can return different answers, particularly for CDN-backed
domains; such differences can create history records.

Quad9 requires HTTP/2 and uses dnspython's native DoH support, supplied by the
shared `dnspython[doh]` layer. The other providers use dnspython with Python's
standard-library HTTP client.

## DynamoDB records

Both tables use on-demand capacity and have replicas in both regions. Examples
below show logical JSON values; DynamoDB's low-level API uses typed attributes.
Both tables use `pk = DNS#`, so a `Query` on that partition key can return all
records, paginating as needed. The application currently uses `BatchGetItem`
or `GetItem` for its per-domain operations.

For example, query all records in either table:

```bash
aws dynamodb query --profile ns --region us-east-1 --table-name nslookup \
  --key-condition-expression 'pk = :pk' \
  --expression-attribute-values '{":pk":{"S":"DNS#"}}'

aws dynamodb query --profile ns --region us-east-1 --table-name history \
  --key-condition-expression 'pk = :pk' \
  --expression-attribute-values '{":pk":{"S":"DNS#"}}'
```

### `nslookup`

The partition key is `pk = DNS#`; the sort key is `sk = DNS#<domain>`.

```json
{
  "pk": "DNS#",
  "sk": "DNS#example.com",
  "ran": "2026-12-25",
  "a": ["192.0.2.1"],
  "aaa": ["2001:db8::1"],
  "mx": ["10 mail.example.com."]
}
```

`ran` is the last successful UTC date. The three DNS fields are sorted lists;
each MX value includes its preference and fully qualified exchange. A missing
record type or NXDOMAIN is stored as an empty list. DNS and network failures
are retried instead of being saved as empty answers.

To read a current record in the nslookup account:

```bash
aws dynamodb get-item --profile ns --region us-east-1 \
  --table-name nslookup \
  --key '{"pk":{"S":"DNS#"},"sk":{"S":"DNS#example.com"}}'
```

### `history`

The partition key is `pk = DNS#` and the sort key is
`sk = DNS#<domain>#<yyyy>#<mm>#<dd>`, using the **previous** record's `ran`
date. A history item contains the previous current record plus this sort key:

```json
{
  "pk": "DNS#",
  "sk": "DNS#example.com#2026#12#24",
  "ran": "2026-12-24",
  "a": ["192.0.2.2"],
  "aaa": [],
  "mx": []
}
```

Only changes to an existing record create history. The first result and
unchanged results do not. The dated key permits at most one stored history
item per domain and date; a later write to the same key replaces it. Query
either table with `pk = DNS#` to read all records, or constrain the sort key to
read a domain's records. History has no automatic expiry.

## Cross-account access

The table resource policies grant the accounts in Systems Manager parameters
`/account/agent` and `/account/beta` `GetItem`, `BatchGetItem`, and `Query`
access in both regions. The `nslookup` Lambda resource policy permits those
accounts to invoke it in both regions.

The calling identities also need their own IAM permissions. For cross-account
DynamoDB calls, supply the full regional table ARN, for example
`arn:aws:dynamodb:us-east-1:<nslookup-account-id>:table/nslookup`, rather than
the table name. Use the corresponding regional Lambda ARN for invocation.

## Deployment

On the **first** deployment, create the replicas without cross-account
resource policies, then apply those policies and deploy the functions:

```bash
cdk deploy NslookupTables --context bootstrap_tables=true --profile ns
cdk deploy NslookupTables Nslookup-us-east-1 Nslookup-us-west-2 --profile ns
```

CloudFormation cannot create a replica and attach its resource policy in the
same operation. Subsequent deployments use the second command only.

The `pk`/`sk` key schema is not mutable on existing DynamoDB tables. Before
deploying this schema change to existing tables, migrate or recreate the tables
with the new keys and preserve/backfill records as needed.

The layer is created from `python3.15/dnspython.zip` in the regional shared buckets
`packages-use1-lukach-io` and `packages-usw2-lukach-io`. The CloudFormation
execution role needs access to those objects. Build them with
`dnspython[doh]` for Quad9. The objects are not versioned in this stack:
replacing a zip alone does **not** publish a new Lambda layer version; update
the layer configuration and redeploy to pick it up.

### GitHub Actions runner

`NslookupRunner` creates the `nslookup` CodeBuild project and a GitHub
`WORKFLOW_JOB_QUEUED` webhook using an existing GitHub CodeConnections
connection in `us-east-2`. Deploy it once with:

```bash
cdk deploy NslookupRunner --profile ns \
  --parameters 'NslookupRunner:GitHubConnectionArn=<connection-arn>'
```

Set the repository's GitHub Actions secret `ROLE` to the ARN of the GitHub
OIDC role from `NslookupStack`. The
[`nslookup` workflow](.github/workflows/nslookup.yaml) runs on pushes to
`main` and monthly, using an ephemeral CodeBuild runner. It installs
dependencies, runs the Python tests, and deploys all CDK stacks. CodeBuild
usage and the resources deployed by the workflow can incur charges.

## Operations and cost

- SQS uses at-least-once delivery. The resolver reports individual batch
  failures for retry, and messages exceeding the queue's receive limit go to
  the regional DLQ. The source queue retains messages for four days and the
  DLQ for 14 days.
- No DLQ alarms or notifications are configured. As a future improvement,
  consider adding alarms and notifications for DLQ messages, and monitoring
  queue age, Lambda errors and throttling, provider failures, replication
  latency, and costs. Alarms and notifications may incur charges.
- Conditional writes prevent stale messages from overwriting newer local
  records. Global-table replication is asynchronous, however, so concurrent
  processing in both regions can still duplicate work or cause write conflicts.
  A transaction is atomic only in the region where it was written.
- Global-table replication, daily current-record updates, SQS requests, Lambda,
  and retained history incur costs. Resolver concurrency is capped at 20 per
  regional event source; tune it for workload and provider limits.
- Lambda polls both queues even when they are empty, producing billable SQS
  requests after any applicable free tier. The configured concurrency limit
  disables Lambda's low-traffic optimization that can reduce polling.
  DynamoDB data and CloudWatch logs can incur storage charges even when the
  application is idle; Lambda log groups retain logs for one week.
