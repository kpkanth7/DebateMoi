"""Cosmos persistence for FastAPI, with conditional writes around every paid claim."""

import hashlib
import json
from datetime import datetime, timedelta
from math import ceil
from time import sleep, time

from azure.core.exceptions import AzureError
from azure.cosmos import CosmosClient
from azure.cosmos.exceptions import CosmosBatchOperationError, CosmosResourceNotFoundError
from azure.identity import ManagedIdentityCredential
from langchain_azure_cosmosdb import CosmosDBSaverSync

import graph
import spending
from rate_limiter import Admission, RateLimiter
from storage import StorageUnavailable, checkpoint_expiration

# Traffic and storage are small by design. The ledger and visitor admission need
# all their writes in the same logical partition for Cosmos transactional batches.
PARTITION = "debatemoi"
OPERATIONS = "operations"
CHECKPOINTS = "checkpoints"
VISITOR_TTL = 8 * 24 * 3600
RECOVERY_TTL = 30 * 24 * 3600


def new_document(id, **fields):
    return {"id": id, "partition": PARTITION, **fields}


def write(previous, document):
    if previous is None:
        return ("create", (document,))
    body = {key: value for key, value in document.items() if not key.startswith("_")}
    return ("replace", (previous["id"], body), {"if_match_etag": previous["_etag"]})


def with_expiration(document, expires_at):
    if expires_at is None:
        return document
    # Cosmos measures TTL from each write. Use the time left on the original deadline.
    return {**document, "ttl": max(1, ceil(expires_at - time()))}


class CheckpointContainer:
    """Apply the debate deadline to snapshots and intermediate LangGraph writes."""

    def __init__(self, container):
        self.container = container

    def __getattr__(self, name):
        return getattr(self.container, name)

    def upsert_item(self, body):
        return self.container.upsert_item(with_expiration(body, checkpoint_expiration.get()))

    def create_item(self, body):
        return self.container.create_item(with_expiration(body, checkpoint_expiration.get()))


def spend_keys(now):
    return [(label, f"spend:{label}:{start.isoformat()}", limit)
            for label, start, limit in spending.windows(now)]


def visitor_key(identifier):
    hashed = hashlib.sha256(identifier.encode()).hexdigest()
    return f"visitor:{RateLimiter._today()}:{hashed}"


class CosmosStore:
    def __init__(self, container, saver, *, client=None, credential=None):
        self.container = container
        self.saver = saver
        self.engine = graph.compile_graph(saver)
        self.client = client
        self.credential = credential

    @classmethod
    def connect(cls, endpoint, database):
        credential = ManagedIdentityCredential()
        client = saver = None
        options = {"connection_timeout": 5, "read_timeout": 15, "retry_total": 2}
        try:
            client = CosmosClient(endpoint, credential=credential, **options)
            db = client.get_database_client(database)
            container = db.get_container_client(OPERATIONS)
            operations = container.read()
            checkpoints = db.get_container_client(CHECKPOINTS).read()
            if (operations["partitionKey"]["paths"] != ["/partition"] or operations.get("defaultTtl") != -1
                    or checkpoints["partitionKey"]["paths"] != ["/partition_key"]
                    or checkpoints.get("defaultTtl") != -1):
                raise StorageUnavailable("Cosmos containers have unexpected partition or retention settings.")
            saver = CosmosDBSaverSync(database, CHECKPOINTS, endpoint=endpoint, cosmos_client_kwargs=options)
            saver.container = CheckpointContainer(saver.container)
            return cls(container, saver, client=client, credential=credential)
        except Exception:
            if saver is not None:
                saver.close()
            if client is not None:
                client.close()
            credential.close()
            raise

    def close(self):
        self.saver.close()
        if self.client is not None:
            self.client.close()
        if self.credential is not None:
            self.credential.close()

    def _read(self, id):
        try:
            return self.container.read_item(id, partition_key=PARTITION)
        except CosmosResourceNotFoundError:
            return None
        except AzureError as exc:
            raise StorageUnavailable("Could not read saved debate data.") from exc

    def _transact(self, prepare):
        for attempt in range(8):
            operations, result = prepare()
            if not operations:
                return result
            try:
                self.container.execute_item_batch(operations, partition_key=PARTITION)
                return result
            except CosmosBatchOperationError as exc:
                # Retry only a rejected batch. An ambiguous commit is never
                # treated as authorization to dispatch a provider request.
                if exc.status_code not in (409, 412):
                    raise StorageUnavailable("Could not commit debate data.") from exc
            except AzureError as exc:
                raise StorageUnavailable("Could not commit debate data.") from exc
            sleep(0.005 * (attempt + 1))
        raise StorageUnavailable("Debate storage is busy. Try again.")

    def read_run(self, key):
        return self._read("run:" + key)

    def get_remaining(self, visitor):
        item = self._read(visitor_key(visitor))
        return max(0, RateLimiter.MAX_DEBATES_PER_DAY - (item["count"] if item else 0))

    def admit(self, key, row, visitor):
        def prepare():
            if self.read_run(key) is not None:
                return [], Admission.DUPLICATE
            counter_id = visitor_key(visitor)
            counter = self._read(counter_id)
            count = counter["count"] if counter else 0
            if count >= RateLimiter.MAX_DEBATES_PER_DAY:
                return [], Admission.LIMIT_REACHED
            expires_at = row["started"] + RECOVERY_TTL
            debate = new_document("run:" + key, **row, expires_at=expires_at)
            return [
                write(counter, new_document(counter_id, count=count + 1, ttl=VISITOR_TTL)),
                write(None, with_expiration(debate, expires_at)),
            ], Admission.ALLOWED

        return self._transact(prepare)

    def mutate_run(self, key, change):
        def prepare():
            row = self.read_run(key)
            updates = change(row)
            if updates is None:
                return [], None
            updated = {**row, **updates}
            return [write(row, with_expiration(updated, row.get("expires_at")))], updated

        return self._transact(prepare)

    def _budget(self, now, run_id, amount, judge_hold):
        leases = self._read("leases")
        active = {
            key: lease for key, lease in (leases["runs"] if leases else {}).items()
            if key != run_id and lease["expires"] > now.isoformat()
        }
        if len(active) >= spending.MAX_ACTIVE_RUNS:
            raise spending.BudgetBlocked("All debate slots are busy. Please try again later.")
        held = sum(lease["judge_hold"] for lease in active.values())
        counters = []
        for label, key, limit in spend_keys(now):
            previous = self._read(key)
            charged = previous["charged"] if previous else 0
            if charged + held + judge_hold + amount > limit:
                raise spending.BudgetBlocked(f"The remaining {label} allowance cannot cover this request.")
            counters.append((previous, new_document(key, charged=charged + amount)))
        return leases, active, counters

    def preflight(self, now, amount):
        self._budget(now, "", amount, 0)

    def reserve(self, clock, run_id, role, round_no, attempt, model, amount, judge_hold):
        token = json.dumps([run_id, role, round_no, attempt], separators=(",", ":"))
        call_id = "call:" + hashlib.sha256(token.encode()).hexdigest()

        def prepare():
            if self._read(call_id) is not None:
                raise spending.BudgetBlocked("This model request was already submitted.")
            now = clock()
            leases, active, counters = self._budget(now, run_id, amount, judge_hold)
            active[run_id] = {
                "expires": (now + timedelta(minutes=5)).isoformat(),
                "judge_hold": judge_hold,
            }
            call = new_document(
                call_id, kind="call", run_id=run_id, started=now.isoformat(),
                role=role, round_no=round_no, attempt=attempt, model=model,
                price_date=spending.PRICE_DATE, reserved=amount, charged=amount,
                outcome="pending",
            )
            return [
                write(leases, new_document("leases", runs=active)),
                *(write(before, after) for before, after in counters),
                write(None, call),
            ], call_id

        return self._transact(prepare)

    def settle(self, call_id, outcome, cost, metrics):
        def prepare():
            call = self._read(call_id)
            if call is None or call["outcome"] != "pending":
                raise spending.BudgetBlocked("Could not reconcile this request. Further calls stopped.")
            charged = call["reserved"] if cost is None else cost
            updated = {**call, "charged": charged, "outcome": outcome, "metrics": metrics}
            operations = [write(call, updated)]
            delta = charged - call["reserved"]
            if delta:
                for _, key, _ in spend_keys(datetime.fromisoformat(call["started"])):
                    counter = self._read(key)
                    if counter is None or counter["charged"] + delta < 0:
                        raise StorageUnavailable("The spending ledger could not be reconciled.")
                    operations.append(write(counter, {**counter, "charged": counter["charged"] + delta}))
            return operations, None

        self._transact(prepare)

    def release(self, run_id):
        def prepare():
            leases = self._read("leases")
            if leases is None or run_id not in leases["runs"]:
                return [], None
            active = {key: lease for key, lease in leases["runs"].items() if key != run_id}
            return [write(leases, new_document("leases", runs=active))], None

        self._transact(prepare)

    def attempts(self, run_id):
        try:
            calls = list(self.container.query_items(
                query="SELECT * FROM c WHERE c.kind = 'call' AND c.run_id = @run_id ORDER BY c.started",
                parameters=[{"name": "@run_id", "value": run_id}],
                partition_key=PARTITION,
            ))
        except AzureError as exc:
            raise StorageUnavailable("Could not read debate usage.") from exc
        return [
            dict(role=call["role"], round_no=call["round_no"], attempt=call["attempt"],
                 model=call["model"], outcome=call["outcome"], charged=call["charged"],
                 **(call.get("metrics") or {}))
            for call in calls
        ]
