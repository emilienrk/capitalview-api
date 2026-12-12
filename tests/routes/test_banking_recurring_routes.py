"""
Route tests for /banking/recurring: the decisions and corrections a user
makes, and how each survives what the next rebuild finds.
"""
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from main import app
from models.banking import BankTransaction
from models.user import User
from services.encryption import hash_index
from tests.services.test_banking_flows import USER, _raw, _store
from tests.services.test_banking_real_cashflow import CURRENT, _ops
from tests.services.test_banking_recurring import _months

EDF = "PRLV SEPA EDF clients particuliers"
CLAUDE = "CARTE ANTHROPIC* CLAUDE CB*0837"
# A transfer to a person.
POCKET_MONEY = "VIR SEPA MARIE DUPONT"


@pytest.fixture(autouse=True)
def _override_deps(session, master_key):
    from database import get_session
    from services.auth import get_current_user, get_master_key

    app.dependency_overrides.clear()
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: User(
        uuid=USER, auth_salt="salt", username="t", email="t@test", password_hash="x"
    )
    app.dependency_overrides[get_master_key] = lambda: master_key
    yield
    app.dependency_overrides.clear()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _items(client: TestClient) -> list[dict]:
    response = client.get("/banking/recurring")
    assert response.status_code == 200
    return response.json()["items"]


def _one(client: TestClient) -> dict:
    [item] = _items(client)
    return item


def _to_confirm(client: TestClient) -> int:
    return client.get("/banking/transfer-questions").json()["recurring"]


def _decide(client: TestClient, transaction_id: str, decision: str, **extra) -> dict | None:
    response = client.post(
        "/banking/recurring/decisions", json={"transaction_id": transaction_id, "decision": decision, **extra},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _ids(client: TestClient, period: str) -> dict[str, str]:
    response = client.get(f"/banking/transactions?period={period}")
    return {tx["label"]: tx["id"] for tx in response.json()["transactions"]}


def test_an_operation_of_another_user_is_not_found(client, session, master_key):
    _store(session, master_key, "stranger", _raw("21.60", "DBIT", "2026-03-02", ref="stranger-1", label=CLAUDE))
    [row] = session.exec(select(BankTransaction)).all()
    assert client.post(
        "/banking/recurring/decisions", json={"transaction_id": row.uuid, "decision": "confirm"},
    ).status_code == 404
    assert client.post("/banking/recurring", json={"transaction_id": row.uuid}).status_code == 404


def test_a_user_without_a_bank_account_reads_an_empty_list(client):
    # Not everyone imports their bank: the tab answers, empty, rather than
    # failing on totals it has nothing to add up.
    body = client.get("/banking/recurring").json()
    assert (body["items"], body["currency"]) == ([], "EUR")
    assert (Decimal(str(body["monthly_total"])), Decimal(str(body["annual_total"]))) == (0, 0)
    assert client.get("/banking/review-queue").json()["recurring_count"] == 0


def test_an_unknown_recurring_payment_is_not_found(client):
    assert client.patch("/banking/recurring/nope", json={"name": "x"}).status_code == 404
    assert client.delete("/banking/recurring/nope").status_code == 404
    assert client.get("/banking/recurring/nope/operations").status_code == 404
    assert client.post("/banking/recurring/nope/merge", json={"other_id": "other"}).status_code == 404


def test_confirmed_the_next_debit_counts_without_asking_again(client, session, master_key):
    _ops(session, master_key, *_months(CURRENT, "2026-01", 3, 2, "21.60", POCKET_MONEY))
    candidate = _one(client)
    assert (candidate["state"], _to_confirm(client)) == ("candidate", 1)

    confirmed = _decide(client, candidate["transaction_id"], "confirm", name="Argent de poche")
    assert (confirmed["state"], confirmed["name"], _to_confirm(client)) == ("confirmed", "Argent de poche", 0)

    _ops(session, master_key, (CURRENT, "2026-04-02", "21.60", "DBIT", POCKET_MONEY))
    item = _one(client)
    assert (item["id"], item["state"], item["occurrence_count"]) == (confirmed["id"], "confirmed", 4)
    april = client.get("/banking/transactions?period=2026-04").json()["transactions"][0]
    assert april["recurring"]["id"] == confirmed["id"] and april["recurring_question"] is None


def test_refused_it_asks_no_more_and_counts_nothing_even_a_month_later(client, session, master_key):
    _ops(session, master_key, *_months(CURRENT, "2026-01", 3, 2, "21.60", CLAUDE))
    refused = _decide(client, _one(client)["transaction_id"], "refuse")
    assert refused["state"] == "refused"

    _ops(session, master_key, (CURRENT, "2026-04-02", "21.60", "DBIT", CLAUDE))
    item = _one(client)
    assert (item["state"], item["occurrence_count"], _to_confirm(client)) == ("refused", 4, 0)
    april = client.get("/banking/transactions?period=2026-04").json()["transactions"][0]
    assert april["recurring"] is None and april["recurring_question"] is None


def test_a_decision_is_found_again_once_its_operations_are_imported_again(client, session, master_key):
    # Two contracts with one supplier: the refusal is about one of them.
    contracts = [*_months(CURRENT, "2025-06", 8, 5, "60.00", EDF), *_months(CURRENT, "2025-06", 8, 20, "15.00", EDF)]
    _ops(session, master_key, *contracts)
    refused = _decide(client, next(i for i in _items(client) if Decimal(i["amount"]) == 60)["transaction_id"], "refuse")

    for row in session.exec(select(BankTransaction)).all():
        session.delete(row)
    session.commit()
    # Imported again, with the month since: every operation under a new id.
    for n, (account, day, amount, direction, label) in enumerate([*contracts, (CURRENT, "2026-02-05", "60.00", "DBIT", EDF)]):
        again = "61.20" if amount == "60.00" else amount
        _store(session, master_key, account, _raw(again, direction, day, ref=f"again-{n}", label=label))

    assert {Decimal(item["amount"]): (item["id"], item["state"]) for item in _items(client)} == {
        Decimal("61.20"): (refused["id"], "refused"), Decimal("15"): (None, "candidate"),
    }


def test_a_decision_holds_through_a_price_its_identity_no_longer_matches(client, session, master_key):
    _ops(session, master_key, *_months(CURRENT, "2025-06", 8, 5, "60.00", EDF))
    confirmed = _decide(client, _one(client)["transaction_id"], "confirm")

    _ops(session, master_key, *_months(CURRENT, "2026-02", 3, 5, "90.00", EDF))

    item = _one(client)
    assert (item["id"], Decimal(item["amount"]), item["occurrence_count"]) == (confirmed["id"], 90, 11)


def test_an_annual_charge_seen_once_is_marked_by_hand(client, session, master_key):
    _ops(
        session, master_key,
        (CURRENT, "2026-03-10", "89.00", "DBIT", "CARTE DECATHLON CB*0837"),
        # A purchase at the same shop a month later is not a second due date.
        (CURRENT, "2026-04-10", "12.00", "DBIT", "CARTE DECATHLON CB*0837"),
    )
    [operation] = _ids(client, "2026-03").values()

    response = client.post("/banking/recurring", json={"transaction_id": operation, "cadence": "annual"})

    assert response.status_code == 201
    body = response.json()
    assert (body["state"], body["cadence"], body["occurrence_count"], body["next_date"]) == (
        "confirmed", "annual", 1, "2027-03-10",
    )


def test_a_credit_counted_as_income_is_marked_as_a_recurring_income(client, session, master_key):
    _ops(session, master_key, (CURRENT, "2026-03-10", "1850.00", "CRDT", "VIR SEPA VILMORIN SALAIRE"))
    [operation] = _ids(client, "2026-03").values()

    response = client.post("/banking/recurring", json={"transaction_id": operation})

    assert response.status_code == 201
    assert (response.json()["direction"], response.json()["state"]) == ("income", "confirmed")
    # Listed with the income, never among the payments.
    assert _items(client) == []
    [item] = client.get("/banking/recurring?direction=income").json()["items"]
    assert item["id"] == response.json()["id"]


def test_a_credit_counted_as_an_expense_cannot_be_marked(client, session, master_key):
    _ops(session, master_key, (CURRENT, "2026-03-10", "25.00", "CRDT", "AVOIR AMAZON EU"))
    [operation] = _ids(client, "2026-03").values()
    client.put(f"/banking/transactions/{operation}/type", json={"type": "EXPENSE", "scope": "operation"})

    assert client.post("/banking/recurring", json={"transaction_id": operation}).status_code == 409


def test_a_debit_under_a_new_name_can_be_attached(client, session, master_key):
    _ops(
        session, master_key,
        *_months(CURRENT, "2025-06", 8, 5, "60.00", EDF),
        # The same contract under another name, and at another price.
        (CURRENT, "2026-02-05", "64.00", "DBIT", "PRLV SEPA ELECTRICITE DE FRANCE"),
    )
    stored = _decide(client, _one(client)["transaction_id"], "confirm")
    renamed = _ids(client, "2026-02")["PRLV SEPA ELECTRICITE DE FRANCE"]

    response = client.post(
        f"/banking/recurring/{stored['id']}/operations", json={"transaction_id": renamed, "action": "include"},
    )

    assert response.status_code == 200
    assert response.json()["occurrence_count"] + response.json()["extra_count"] == 8
    members = client.get(f"/banking/recurring/{stored['id']}/operations").json()
    assert renamed in {tx["id"] for tx in members}
    assert next(tx for tx in members if tx["id"] == renamed)["recurring"]["role"] == "manual"


def test_a_detached_debit_no_longer_counts(client, session, master_key):
    _ops(session, master_key, *_months(CURRENT, "2025-06", 8, 5, "60.00", EDF))
    stored = _decide(client, _one(client)["transaction_id"], "confirm")
    november = _ids(client, "2025-11")[EDF]

    client.post(f"/banking/recurring/{stored['id']}/operations", json={"transaction_id": november, "action": "exclude"})

    assert _one(client)["occurrence_count"] == 7
    assert client.get("/banking/transactions?period=2025-11").json()["transactions"][0]["recurring"] is None


def test_two_recurring_payments_merge_into_one(client, session, master_key):
    _ops(
        session, master_key,
        *_months(CURRENT, "2025-01", 8, 27, "11.99", "PRLV SEPA ORANGE SA"),
        *_months(CURRENT, "2025-09", 8, 16, "16.99", "PRLV SEPA BOUYGUES TELECOM"),
    )
    orange, bouygues = sorted(_items(client), key=lambda item: item["first_date"])
    confirmed = _decide(client, orange["transaction_id"], "confirm")

    response = client.post(
        f"/banking/recurring/{confirmed['id']}/merge", json={"other_transaction_id": bouygues["transaction_id"]},
    )

    assert response.status_code == 200
    merged = _one(client)
    assert (merged["id"], merged["occurrence_count"], merged["name"]) == (confirmed["id"], 16, "Bouygues Telecom")

    # Found again by its anchors on every rebuild: the next debits join it.
    _ops(session, master_key, *_months(CURRENT, "2026-05", 2, 16, "16.99", "PRLV SEPA BOUYGUES TELECOM"))
    assert (_one(client)["id"], _one(client)["occurrence_count"]) == (confirmed["id"], 18)


def test_a_merge_keeps_what_the_user_set_on_either_side(client, session, master_key):
    _ops(
        session, master_key,
        *_months(CURRENT, "2025-01", 8, 27, "11.99", "PRLV SEPA ORANGE SA"),
        *_months(CURRENT, "2025-09", 8, 16, "16.99", "PRLV SEPA BOUYGUES TELECOM"),
    )
    orange, bouygues = sorted(_items(client), key=lambda item: item["first_date"])
    renamed = _decide(client, bouygues["transaction_id"], "confirm")
    client.patch(f"/banking/recurring/{renamed['id']}", json={"name": "Box internet", "nature": "telecom"})
    ended = _decide(client, orange["transaction_id"], "confirm")

    response = client.post(f"/banking/recurring/{ended['id']}/merge", json={"other_id": renamed["id"]})

    assert response.status_code == 200
    merged = _one(client)
    assert (merged["id"], merged["name"], merged["nature"]) == (ended["id"], "Box internet", "telecom")


def test_a_merge_shows_the_whole_history_of_both(client, session, master_key):
    _ops(
        session, master_key,
        *_months(CURRENT, "2025-01", 8, 27, "11.99", "PRLV SEPA ORANGE SA"),
        *_months(CURRENT, "2025-09", 8, 16, "16.99", "PRLV SEPA BOUYGUES TELECOM"),
    )
    orange, bouygues = sorted(_items(client), key=lambda item: item["first_date"])
    other = _decide(client, bouygues["transaction_id"], "confirm")
    kept = _decide(client, orange["transaction_id"], "confirm")

    client.post(f"/banking/recurring/{kept['id']}/merge", json={"other_id": other["id"]})

    merged = _one(client)
    assert (merged["first_date"][:7], merged["occurrence_count"]) == ("2025-01", 16)
    assert Decimal(merged["paid_total"]) == 8 * Decimal("11.99") + 8 * Decimal("16.99")
    assert [m["month"] for m in merged["paid_by_month"]][::7] == ["2025-01", "2025-08", "2026-03"]
    operations = client.get(f"/banking/recurring/{kept['id']}/operations").json()
    assert len(operations) == 16
    assert {op["label"] for op in operations} == {"PRLV SEPA ORANGE SA", "PRLV SEPA BOUYGUES TELECOM"}


def test_a_merge_keeps_the_name_of_the_one_merged_into(client, session, master_key):
    _ops(
        session, master_key,
        *_months(CURRENT, "2025-01", 8, 27, "11.99", "PRLV SEPA ORANGE SA"),
        *_months(CURRENT, "2025-09", 8, 16, "16.99", "PRLV SEPA BOUYGUES TELECOM"),
    )
    orange, bouygues = sorted(_items(client), key=lambda item: item["first_date"])
    other = _decide(client, bouygues["transaction_id"], "confirm", name="Bouygues")
    kept = _decide(client, orange["transaction_id"], "confirm", name="Forfait mobile")

    client.post(f"/banking/recurring/{kept['id']}/merge", json={"other_id": other["id"]})

    assert _one(client)["name"] == "Forfait mobile"


def _phones(session, master_key, bouygues_from: str = "2025-09") -> None:
    _ops(
        session, master_key,
        *_months(CURRENT, "2025-01", 8, 27, "11.99", "PRLV SEPA ORANGE SA"),
        *_months(CURRENT, bouygues_from, 8, 16, "16.99", "PRLV SEPA BOUYGUES TELECOM"),
    )


def _merged_phones(client, session, master_key, bouygues_from: str = "2025-09") -> tuple[dict, dict]:
    """Orange merged into Bouygues: (the merged recurring, Orange's decision)."""
    _phones(session, master_key, bouygues_from)
    orange, bouygues = sorted(_items(client), key=lambda item: item["first_date"])
    absorbed = _decide(client, orange["transaction_id"], "confirm", name="Ancien forfait")
    kept = _decide(client, bouygues["transaction_id"], "confirm")
    client.post(f"/banking/recurring/{kept['id']}/merge", json={"other_id": absorbed["id"]})
    return _one(client), absorbed


def test_a_merge_lists_each_part_with_what_it_paid(client, session, master_key):
    # Bouygues starts the month Orange ends: that month holds both.
    merged, absorbed = _merged_phones(client, session, master_key, bouygues_from="2025-08")

    orange, bouygues = merged["parts"]
    assert (orange["id"], orange["name"], orange["is_root"]) == (absorbed["id"], "Ancien forfait", False)
    assert (bouygues["id"], bouygues["name"], bouygues["is_root"]) == (merged["id"], "Bouygues Telecom", True)
    assert (orange["first_date"], orange["last_date"], len(orange["transaction_ids"])) == ("2025-01-27", "2025-08-27", 8)
    assert Decimal(orange["paid_total"]) == 8 * Decimal("11.99")
    august = next(month for month in merged["paid_by_month"] if month["month"] == "2025-08")
    assert {part: Decimal(amount) for part, amount in august["by_part"].items()} == {
        absorbed["id"]: Decimal("11.99"), merged["id"]: Decimal("16.99"),
    }
    # The merged one keeps the name a part was given when it has none.
    assert merged["name"] == "Ancien forfait"


def test_a_recurring_never_merged_has_no_parts(client, session, master_key):
    _ops(session, master_key, *_months(CURRENT, "2025-01", 8, 27, "11.99", "PRLV SEPA ORANGE SA"))
    _decide(client, _one(client)["transaction_id"], "confirm")

    assert _one(client)["parts"] == []
    assert all(month["by_part"] == {} for month in _one(client)["paid_by_month"])


def test_undoing_a_merge_lists_the_part_again_as_it_was(client, session, master_key):
    merged, absorbed = _merged_phones(client, session, master_key)

    response = client.delete(f"/banking/recurring/{absorbed['id']}/merge")

    assert response.status_code == 200
    assert (response.json()["id"], response.json()["occurrence_count"], response.json()["parts"]) == (merged["id"], 8, [])
    orange, bouygues = sorted(_items(client), key=lambda item: item["first_date"])
    assert (orange["id"], orange["name"], orange["occurrence_count"]) == (absorbed["id"], "Ancien forfait", 8)
    assert (bouygues["id"], bouygues["name"]) == (merged["id"], "Bouygues Telecom")


def test_a_decision_on_a_merge_leaves_it_undoable(client, session, master_key):
    # Confirming again anchors the root on its own operations, not on the part's.
    merged, absorbed = _merged_phones(client, session, master_key)
    _decide(client, merged["transaction_id"], "confirm", name="Forfait mobile")

    client.delete(f"/banking/recurring/{absorbed['id']}/merge")

    orange, bouygues = sorted(_items(client), key=lambda item: item["first_date"])
    assert (orange["id"], orange["occurrence_count"]) == (absorbed["id"], 8)
    assert (bouygues["id"], bouygues["name"], bouygues["occurrence_count"]) == (merged["id"], "Forfait mobile", 8)


def test_a_series_never_decided_comes_back_confirmed_when_its_merge_is_undone(client, session, master_key):
    _phones(session, master_key)
    orange, bouygues = sorted(_items(client), key=lambda item: item["first_date"])
    kept = _decide(client, bouygues["transaction_id"], "confirm")
    client.post(f"/banking/recurring/{kept['id']}/merge", json={"other_transaction_id": orange["transaction_id"]})
    [part] = [part for part in _one(client)["parts"] if not part["is_root"]]

    client.delete(f"/banking/recurring/{part['id']}/merge")

    states = {item["id"]: item["state"] for item in _items(client)}
    assert states == {kept["id"]: "confirmed", part["id"]: "confirmed"}


def test_merging_a_merge_lets_each_part_be_undone_alone(client, session, master_key):
    _phones(session, master_key)
    _ops(session, master_key, *_months(CURRENT, "2026-05", 8, 5, "19.99", "PRLV SEPA FREE MOBILE"))
    orange, bouygues, free = sorted(_items(client), key=lambda item: item["first_date"])
    a, b, c = (_decide(client, item["transaction_id"], "confirm") for item in (orange, bouygues, free))
    client.post(f"/banking/recurring/{b['id']}/merge", json={"other_id": a["id"]})
    client.post(f"/banking/recurring/{c['id']}/merge", json={"other_id": b["id"]})

    assert [part["id"] for part in _one(client)["parts"]] == [a["id"], b["id"], c["id"]]
    client.delete(f"/banking/recurring/{b['id']}/merge")

    assert sorted(len(item["parts"]) for item in _items(client)) == [0, 2]


def test_undoing_what_was_never_merged_is_refused(client, session, master_key):
    _ops(session, master_key, *_months(CURRENT, "2025-01", 8, 27, "11.99", "PRLV SEPA ORANGE SA"))
    decided = _decide(client, _one(client)["transaction_id"], "confirm")

    assert client.delete(f"/banking/recurring/{decided['id']}/merge").status_code == 409


def test_forgetting_a_merge_forgets_its_parts(client, session, master_key):
    merged, _ = _merged_phones(client, session, master_key)
    # A part is undone from its recurring: the history lists the merge once.
    said = [item["id"] for item in client.get("/banking/history").json() if item["kind"] == "recurring"]
    assert said == [merged["id"]]

    assert client.delete(f"/banking/recurring/{merged['id']}").status_code == 204

    assert {(item["id"], item["state"]) for item in _items(client)} == {(None, "candidate")}
    assert len(_items(client)) == 2


def test_forgetting_a_decision_asks_again(client, session, master_key):
    _ops(session, master_key, *_months(CURRENT, "2026-01", 3, 2, "21.60", POCKET_MONEY))
    refused = _decide(client, _one(client)["transaction_id"], "refuse")

    assert client.delete(f"/banking/recurring/{refused['id']}").status_code == 204

    assert (_one(client)["state"], _one(client)["id"], _to_confirm(client)) == ("candidate", None, 1)


def test_renamed_and_ended_on(client, session, master_key):
    _ops(session, master_key, *_months(CURRENT, "2025-06", 8, 5, "60.00", EDF))
    stored = _decide(client, _one(client)["transaction_id"], "confirm")

    response = client.patch(
        f"/banking/recurring/{stored['id']}", json={"name": "Électricité", "ended_on": "2026-01-20"},
    )

    body = response.json()
    assert (body["name"], body["ended_on"], body["status"]) == ("Électricité", "2026-01-20", "ended")
    cleared = client.patch(f"/banking/recurring/{stored['id']}", json={"ended_on": None}).json()
    assert (cleared["name"], cleared["ended_on"]) == ("Électricité", None)


def test_what_was_paid_over_the_whole_history_month_by_month(client, session, master_key):
    _ops(session, master_key, *_months(CURRENT, "2025-06", 8, 5, "60.00", EDF))

    item = _one(client)

    assert Decimal(item["paid_total"]) == Decimal("480.00")
    assert [(m["month"], Decimal(m["amount"])) for m in item["paid_by_month"]] == [
        (f"{year}-{month:02d}", Decimal("60.00")) for year, month in [(2025, m) for m in range(6, 13)] + [(2026, 1)]
    ]


def test_the_nature_is_the_user_s_alone(client, session, master_key):
    _ops(session, master_key, *_months(CURRENT, "2025-06", 8, 5, "60.00", EDF))
    unfiled = _one(client)
    assert unfiled["nature"] is None

    stored = _decide(client, unfiled["transaction_id"], "confirm")
    filed = client.patch(f"/banking/recurring/{stored['id']}", json={"nature": "energy"}).json()
    assert filed["nature"] == "energy"
    assert _one(client)["nature"] == "energy"

    cleared = client.patch(f"/banking/recurring/{stored['id']}", json={"nature": None}).json()
    assert cleared["nature"] is None


def test_nothing_about_the_operations_sits_in_clear(client, session, master_key):
    _ops(session, master_key, *_months(CURRENT, "2025-06", 8, 5, "60.00", EDF))
    _decide(client, _one(client)["transaction_id"], "confirm")
    from models.banking import BankRecurringSeries

    [row] = session.exec(select(BankRecurringSeries)).all()
    stored = " ".join(str(value) for value in row.model_dump().values())
    for tx in session.exec(select(BankTransaction)).all():
        assert tx.uuid not in stored and hash_index(tx.uuid, master_key) not in stored


def test_a_refund_detached_from_one_recurring_payment_stays_another_s(client, session, master_key):
    _ops(
        session, master_key,
        *_months(CURRENT, "2025-06", 8, 5, "60.00", EDF),
        *_months(CURRENT, "2025-06", 8, 20, "15.00", EDF),
        (CURRENT, "2026-01-25", "9.00", "CRDT", "VIR SEPA EDF clients particuliers"),
    )
    items = sorted(_items(client), key=lambda item: Decimal(item["amount"]))
    refund = next(tx for tx in client.get("/banking/transactions?period=2026-01").json()["transactions"] if tx["is_credit"])
    holder = next(item for item in items if item["refunds"]["items"])
    other = next(item for item in items if item is not holder)
    decided = _decide(client, holder["transaction_id"], "confirm")
    _decide(client, other["transaction_id"], "confirm")

    client.post(f"/banking/recurring/{decided['id']}/operations", json={"transaction_id": refund["id"], "action": "exclude"})

    refunds = {item["key"]: [r["id"] for r in item["refunds"]["items"]] for item in _items(client)}
    assert refunds[decided["id"]] == [] and [refund["id"]] in refunds.values()


SALARY = "VIR SEPA VILMORIN & CIE SALAIRE"


def test_income_is_listed_apart_filed_as_income_and_never_merged_with_a_payment(client, session, master_key):
    _ops(
        session, master_key,
        *_months(CURRENT, "2025-06", 8, 28, "1380.71", SALARY, "CRDT"),
        *_months(CURRENT, "2025-06", 8, 5, "60.00", EDF),
    )
    [edf] = _items(client)
    response = client.get("/banking/recurring", params={"direction": "income"})
    assert response.status_code == 200
    [salary] = response.json()["items"]
    assert (response.json()["direction"], salary["direction"], edf["direction"]) == ("income", "income", "expense")

    decided = _decide(client, salary["transaction_id"], "confirm")
    assert client.patch(f"/banking/recurring/{decided['id']}", json={"nature": "salary"}).json()["nature"] == "salary"
    assert client.patch(f"/banking/recurring/{decided['id']}", json={"nature": "housing"}).status_code == 422
    merged = client.post(f"/banking/recurring/{decided['id']}/merge", json={"other_transaction_id": edf["transaction_id"]})
    assert merged.status_code == 409
