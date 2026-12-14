"""Enable Banking connection schemas (BYO application_id + private key)."""

from datetime import date, datetime
from decimal import Decimal
from enum import Enum

from pydantic import BaseModel, Field, field_validator, model_validator

from dtos.bank import BankEntryRequest, BankSyncNotice, ReconciliationStatus


class BankConnectionUpdate(BaseModel):
    """Update the Enable Banking application_id and/or private key.

    Field absent from the payload = unchanged; empty string = deletion of that
    field. Mirrors AIProviderUpdate / update_ai_provider.
    """
    application_id: str | None = None
    private_key: str | None = None


class BankConnectionStatus(BaseModel):
    """State of a user's Enable Banking connection (read-only).

    The private key is never returned, only whether it is configured.
    """
    has_credentials: bool
    application_id: str | None


# ---------------------------------------------------------------------------
# Linking flow DTOs
# ---------------------------------------------------------------------------


class BankConfigCheck(BaseModel):
    """GET /banking/check — the pre-flight diagnostic.

    One GET /application call tells us, in one shot, whether the key is
    valid, the application is active, and CapitalView's callback URL is
    among the declared redirect URLs.
    """
    configured: bool
    key_valid: bool
    application_active: bool
    callback_url_declared: bool
    callback_url: str
    # SANDBOX or PRODUCTION, straight from GET /application. Matched by NAME:
    # the contract's x-enum-descriptions for Environment are misaligned with
    # their values, exactly as for SessionStatus. `None` when unreachable.
    environment: str | None = None
    error: str | None = None


class AspspSummary(BaseModel):
    """One bank entry from GET /aspsps, trimmed to what the flow needs."""
    name: str
    country: str
    logo: str | None = None
    beta: bool = False
    maximum_consent_validity: int


class BankAuthorizeRequest(BaseModel):
    """Body of POST /banking/authorize — the bank the user picked."""
    aspsp_name: str
    aspsp_country: str


class BankAuthorizeResponse(BaseModel):
    """Response of POST /banking/authorize — where to send the browser next."""
    auth_url: str


class BankSessionAccount(BaseModel):
    """One account discovered in a bank session, for the rattachement step.

    The display fields come from the accounts payload of POST /sessions, kept
    in bank_sessions.accounts_enc: a later GET /sessions/{id} returns only
    uid + identification hashes, so nothing here could be re-read from the API.
    Without them the picker can only show opaque base64 hashes.
    """
    identification_hash: str
    name: str | None = None
    product: str | None = None
    currency: str | None = None
    cash_account_type: str | None = None
    usage: str | None = None
    # IBAN when the bank provides one, otherwise the "other" identification
    # (BBAN and friends) — AccountResource.account_id carries either.
    account_id: str | None = None
    linked: bool
    bank_account_uuid: str | None = None


class BankSessionLinkedAccount(BaseModel):
    """One CapitalView account attached to a bank session."""
    bank_account_uuid: str
    name: str
    last_synced_at: date | None = None


class BankSessionSummary(BaseModel):
    """GET /banking/sessions — one authorization the user has granted.

    Retired sessions stay in the list: their `BankAccountLink`s survive consent
    expiry by design, so the status is what tells the user a reconnection is
    the only thing missing.
    """
    uuid: str
    aspsp_name: str | None = None
    aspsp_country: str | None = None
    status: str
    status_message: str
    active: bool
    consent_valid_until: datetime
    authorized_at: datetime
    accounts: list[BankSessionLinkedAccount] = []


class BankAccountLinkRequest(BaseModel):
    """Body of POST /banking/sessions/{uuid}/link — rattachement to a CapitalView account."""
    identification_hash: str
    bank_account_uuid: str


class BankAccountLinkResult(BaseModel):
    """Response of POST /banking/sessions/{uuid}/link."""
    bank_account_uuid: str
    identification_hash: str
    reconnected: bool


class BankAccountUnlinkResult(BaseModel):
    """Response of DELETE /banking/accounts/{uuid}/link.

    `reseeded_accounts` are the accounts that were being deduplicated against
    the detached one and are now scheduled for a full re-seed: whatever the
    detached account had shadowed can finally be stored on them.
    """
    bank_account_uuid: str
    transactions_deleted: int
    reseeded_accounts: list[str]


# ---------------------------------------------------------------------------
# Synchronisation DTOs
# ---------------------------------------------------------------------------


class SyncStatus(str, Enum):
    """The branch one account's sync took."""
    SYNCED = "synced"
    # The once-a-day cap, a no-op and never an error. A failed attempt spends
    # the day too.
    SKIPPED_DAILY_CAP = "skipped_daily_cap"
    # The consent is gone; the link is preserved.
    RECONNECT_REQUIRED = "reconnect_required"
    ERROR = "error"


class BankAccountSyncResult(BaseModel):
    """What one linked account's sync did."""
    bank_account_uuid: str
    status: SyncStatus
    inserted: int = 0
    updated: int = 0
    skipped: int = 0
    # Rows the bank sent without an amount, a direction or a status. Dropped,
    # never fatal — the reconciliation gap is what makes them visible.
    malformed: int = 0
    removed: int = 0
    notice: BankSyncNotice | None = None
    snapshots_written: int = 0
    reconciliation_gap: Decimal | None = None
    # None when no check could run yet (the seeding pass has no bank anchor to
    # compare against).
    reconciliation_status: ReconciliationStatus | None = None
    # The balance type this sync could read: CLBD, OTHR (card) or ITAV. Reported
    # so a support answer does not require a database read.
    balance_type: str | None = None
    # How many rows of the feed carried `balance_after_transaction`. Nothing
    # reads it yet: a bank that fills it hands over each day's balance directly,
    # which would make the walked-back curve unnecessary. Empty on every row of
    # the real Boursorama production capture, so it is measured before anything
    # is built on it.
    balance_after_rows: int = 0
    detail: str | None = None


class BankSyncResponse(BaseModel):
    """Response of POST /banking/sync. The front re-reads the accounts payload
    afterwards rather than depending on this shape."""
    synced: int
    results: list[BankAccountSyncResult]


# ---------------------------------------------------------------------------
# Observed flows (the real counterpart of the declared cashflows)
# ---------------------------------------------------------------------------


class BankFlowMonth(BaseModel):
    """One calendar month of observed movement, in the response's currency."""
    period: str  # YYYY-MM
    inflow: Decimal
    outflow: Decimal
    net: Decimal
    inflow_count: int = 0
    outflow_count: int = 0


class BankFlowCurrencyTotal(BaseModel):
    """Movements in a currency other than the headline one, reported apart.

    Amounts arrive unconverted and with no exchange rate, so they are never
    folded into the main total.
    """
    currency: str
    inflow: Decimal
    outflow: Decimal


class BankFlowsResponse(BaseModel):
    """GET /banking/flows — what actually moved on the linked accounts."""
    currency: str
    months: list[BankFlowMonth]
    inflow: Decimal
    outflow: Decimal
    net: Decimal
    # Averaged over the months carrying data, not over the requested window.
    monthly_inflow: Decimal
    monthly_outflow: Decimal
    covered_months: int
    account_count: int
    # Named so a total spanning several accounts can be checked at a glance.
    account_names: list[str] = []
    # Movements paired as one transfer between two of the user's own accounts:
    # counted, reported, and kept out of the totals.
    internal_transfers_excluded: int
    internal_transfers_amount: Decimal
    # An operation and its cancellation or refund on one account.
    reversals_excluded: int = 0
    reversals_amount: Decimal = Decimal("0")
    # Not yet booked, so deliberately outside the monthly figures.
    pending_count: int
    pending_inflow: Decimal
    pending_outflow: Decimal
    other_currencies: list[BankFlowCurrencyTotal]


class BankTransferStatus(str, Enum):
    """How two operations came to be paired, and whether they count."""
    # Seen once, between two accounts nothing vouches for: offered to the user,
    # and both operations keep counting until they settle it.
    SUGGESTED = "suggested"
    # Touches a regulated savings account, which only its holder's account feeds.
    SAVINGS = "savings"
    # The same two accounts and labels have paired often across the history.
    RECURRING = "recurring"
    # Both labels read like operations the user already confirmed.
    LEARNED = "learned"
    # Bound by the user.
    CONFIRMED = "confirmed"
    # An operation and its cancellation on one account, bound by the user.
    REVERSAL = "reversal"
    # A payment and its refund on one account, found on a shared merchant word.
    REFUND = "refund"


class CashflowType(str, Enum):
    """How an operation counts in the real cashflow, one per operation
    (services/banking/cashflow_types.py). NEUTRAL counts nowhere: money moved
    between the user's own accounts, or came back as it went."""
    INCOME = "INCOME"
    EXPENSE = "EXPENSE"
    SAVING = "SAVING"
    INVESTMENT = "INVESTMENT"
    NEUTRAL = "NEUTRAL"


class TypeSource(str, Enum):
    """What gave an operation its cashflow type, strongest first."""
    PAIR = "pair"
    OVERRIDE = "override"
    # A deposit or a withdrawal the user declared on one of their investment
    # accounts, on the very day and for the very amount, or a fee apart
    # (services/banking/contributions.py).
    CONTRIBUTION = "contribution"
    RULE = "rule"
    # A member of a recurring payment or income the user has not refused
    # (services/banking/recurring_series.py): it is reviewed there, not asked.
    RECURRING = "recurring"
    DEFAULT = "default"
    # An adjustment: it only moves the balance (docs/bank-ledger.md).
    ADJUSTMENT = "adjustment"


class BankContributionMatch(BaseModel):
    """A movement declared on an investment account that this operation could be.

    `exact` means the same day and a single candidate, or the user said so.
    Otherwise it is a nearby amount. Either way the operation counts as an
    investment only once the user said yes, to it or to its label going to that
    account (docs/bank-sorting.md).
    """
    # The declared row, what POST /banking/contribution-decisions names.
    id: str
    account_name: str
    day: date
    amount: Decimal
    # A deposit into the account, as opposed to a withdrawal out of it.
    is_deposit: bool
    exact: bool


class BankTransferAlternative(BaseModel):
    """Another operation as close as the one an offered pair names, that the
    user may pick instead: what it is judged by, the amount being the same."""
    id: str
    account_name: str
    day: date | None
    label: str | None


class BankFlowQuestion(BaseModel):
    """Asked on the last operation of a label nothing types but the user: a
    credit, or a transfer sent. Answered by typing the label — or, for the
    operations facing a deposit or a withdrawal, yes or no to each."""
    choices: list[CashflowType]
    # The operations of the label the answer types.
    operation_count: int
    # What those operations add up to: what the answer can move.
    amount: Decimal


# ---------------------------------------------------------------------------
# Recurring payments and income (services/banking/recurring.py)
# ---------------------------------------------------------------------------


class RecurringDirection(str, Enum):
    """What comes back: a payment in the debits, an income in the credits."""
    EXPENSE = "expense"
    INCOME = "income"


class RecurringCadence(str, Enum):
    WEEKLY = "weekly"
    BIWEEKLY = "biweekly"
    FOURWEEKLY = "fourweekly"
    MONTHLY = "monthly"
    BIMONTHLY = "bimonthly"
    QUARTERLY = "quarterly"
    SEMIANNUAL = "semiannual"
    ANNUAL = "annual"


class RecurringState(str, Enum):
    CONFIRMED = "confirmed"
    # Found, offered: counted once the user confirms it.
    CANDIDATE = "candidate"
    REFUSED = "refused"


class RecurringStatus(str, Enum):
    ACTIVE = "active"
    LATE = "late"
    ENDED = "ended"
    # The account is known only up to `covered_until`, before the next due date.
    STALE = "stale"


class RecurringRole(str, Enum):
    # Paid at a due date.
    REGULAR = "regular"
    # Paid off a due date: a prorata, a regularisation, a debit billed twice, a
    # salary paid early for the holidays.
    EXTRA = "extra"
    # Its refund or its rejection was paired with it: it counts for nothing.
    CANCELLED = "cancelled"
    # A credit from the recurring payment's merchant; for an income, a debit
    # the user attached as taken back.
    REFUND = "refund"
    # Attached by the user.
    MANUAL = "manual"


class RecurringNature(str, Enum):
    """What a payment is for, or where an income comes from, as the user filed
    it. Never guessed: it groups what is paid, it does not judge what could be
    stopped. Each direction takes its own natures, OTHER both
    (services/banking/natures.py)."""
    HOUSING = "housing"
    ENERGY = "energy"
    INSURANCE = "insurance"
    CREDIT = "credit"
    TELECOM = "telecom"
    TRANSPORT = "transport"
    SPORT = "sport"
    LEISURE = "leisure"
    SOFTWARE = "software"
    SALARY = "salary"
    # State or social aid: family allowance, housing benefit, unemployment.
    ALLOWANCE = "allowance"
    PENSION = "pension"
    # A rent received.
    RENTAL = "rental"
    # Money a relative sends.
    SUPPORT = "support"
    INTEREST = "interest"
    OTHER = "other"


class BankRecurringTag(BaseModel):
    """The counted recurring payment or income an operation belongs to."""
    # The user's decision; None for one counted without asking and never decided.
    id: str | None
    # Stable while the series keeps its first operation, decided or not.
    key: str
    direction: RecurringDirection
    name: str
    cadence: RecurringCadence
    role: RecurringRole
    state: RecurringState


class BankRecurringQuestion(BaseModel):
    """Asked on the last operation of a series found but not sure enough to
    count: is this a recurring payment, or a recurring income? Answered by
    POST /banking/recurring/decisions."""
    direction: RecurringDirection
    cadence: RecurringCadence
    amount: Decimal
    variable: bool
    occurrence_count: int
    since: date
    annual_estimate: Decimal
    # The names it was paid under before its current one.
    renamed_from: list[str] = []


class BankTransactionItem(BaseModel):
    """One stored movement, as the bank reported it."""
    id: str
    account_id: str
    account_name: str
    operation_date: date | None
    # Unsigned: the direction is `is_credit`, as in the bank's own contract.
    amount: Decimal
    currency: str
    is_credit: bool
    is_pending: bool
    label: str | None
    # Set when the movement pairs as a transfer between two of the user's own
    # accounts: the account on the other side.
    transfer_account_id: str | None = None
    transfer_account_name: str | None = None
    # The movement on the other side, and how the pair was made.
    transfer_id: str | None = None
    transfer_status: BankTransferStatus | None = None
    # Only on a pair offered to the user, who judges it by the other side: its
    # label and day, the amount being the same.
    transfer_label: str | None = None
    transfer_date: date | None = None
    # Only on a pair offered: what both legs count as once the user says they
    # go together — nowhere, or as saving when one side is a savings account.
    together_type: CashflowType | None = None
    # Only on the leg an offered pair asks on, when others are as close: the
    # operations the user may pick instead of the one named.
    transfer_alternatives: list[BankTransferAlternative] = []
    cashflow_type: CashflowType = CashflowType.EXPENSE
    type_source: TypeSource = TypeSource.DEFAULT
    # The rule typing it, exact or reached from a nearby label.
    type_rule_id: str | None = None
    flow_question: BankFlowQuestion | None = None
    # What the user's investment accounts say about it: the evidence that typed
    # it, or a nearby deposit to judge the question by.
    contribution: BankContributionMatch | None = None
    # Asked whether it is that deposit or withdrawal, yes or no.
    asks_contribution: bool = False
    recurring: BankRecurringTag | None = None
    recurring_question: BankRecurringQuestion | None = None
    # "manual" or "adjustment"; None for an operation the bank or a
    # statement reported (docs/bank-ledger.md).
    origin: str | None = None
    # Whether DELETE /bank/transactions/{id} accepts it.
    deletable: bool = False
    # Its label is separated (docs/bank-sorting.md, R54): it is answered alone,
    # never for the label.
    label_separated: bool = False
    # The bank's interest on a regulated savings account (R46).
    is_interest: bool = False


class BankTransactionsResponse(BaseModel):
    """GET /banking/transactions — one month of operations, with that month's
    totals computed as GET /banking/flows computes them."""
    period: str  # YYYY-MM
    currency: str
    inflow: Decimal
    outflow: Decimal
    net: Decimal
    internal_transfers_excluded: int
    internal_transfers_amount: Decimal
    # Pairs offered to the user this month, not deducted, and flow questions
    # carried by an operation of this month.
    transfer_questions: int = 0
    reversals_excluded: int = 0
    reversals_amount: Decimal = Decimal("0")
    pending_count: int
    pending_inflow: Decimal
    pending_outflow: Decimal
    other_currencies: list[BankFlowCurrencyTotal]
    transactions: list[BankTransactionItem]


class ExportImportStatus(str, Enum):
    """The branch one account of an Enable Banking export import took."""
    IMPORTED = "imported"
    # No link points at this account: nothing to import it into.
    UNLINKED = "unlinked"
    ERROR = "error"
    # Operations stored, curve not written: no usable balance in the export.
    BALANCE_UNAVAILABLE = "balance_unavailable"
    CURVE_ERROR = "curve_error"


class BankExportImportResult(BaseModel):
    bank_account_uuid: str
    status: ExportImportStatus
    inserted: int = 0
    updated: int = 0
    skipped: int = 0
    malformed: int = 0
    snapshots_written: int = 0
    detail: str | None = None


class BankExportImportResponse(BaseModel):
    imported_accounts: int
    results: list[BankExportImportResult]


class BankTransferDecisionKind(str, Enum):
    TRANSFER = "transfer"
    NOT_TRANSFER = "not_transfer"
    REVERSAL = "reversal"


class BankContributionDecisionKind(str, Enum):
    CONTRIBUTION = "contribution"
    NOT_CONTRIBUTION = "not_contribution"


class BankContributionAnswer(BaseModel):
    """An operation, and the declared deposit or withdrawal facing it."""
    transaction_id: str
    contribution_id: str


class BankContributionDecisionCreate(BankContributionAnswer):
    """POST /banking/contribution-decisions — this operation is that declared
    deposit or withdrawal, or it is not; and so are those ticked beside it."""
    kind: BankContributionDecisionKind
    also: list[BankContributionAnswer] = []


class BankHiddenContributionCreate(BaseModel):
    """POST /banking/hidden-contributions — this declared deposit or withdrawal
    came from elsewhere: out of the list of those no operation faces."""
    contribution_id: str


class BankHiddenContributionResult(BaseModel):
    """The id the history withdraws a hidden movement under (DELETE /banking/history/hidden/{id})."""
    id: str


class BankTransferDecisionCreate(BaseModel):
    """POST /banking/transfer-decisions — settle two movements, in either order."""
    transaction_id: str
    other_transaction_id: str
    kind: BankTransferDecisionKind


class BankTransferQuestionMonth(BaseModel):
    period: str  # YYYY-MM
    count: int


class BankTransferQuestionsResponse(BaseModel):
    """GET /banking/transfer-questions — pairs offered to the user and flow
    questions across the whole history, month by month."""
    total: int
    months: list[BankTransferQuestionMonth]
    # Recurring payments and income to confirm, asked in their own tab.
    recurring: int = 0


class BankReviewKind(str, Enum):
    FLOW = "flow"
    TRANSFER = "transfer"
    RECURRING = "recurring"


class BankReviewItem(BaseModel):
    """One question waiting for the user, on the operation that carries it."""
    kind: BankReviewKind
    # Opaque, and the same while the question is: a label's question keeps it
    # when its operations are answered one at a time and the next one carries it.
    group: str
    transaction: BankTransactionItem
    # What the answer can move: the operations of the label for a flow
    # question, the pair's amount for a suggested transfer. For a
    # recurring payment, what it costs a year: the answer moves no total, only
    # what the expenses say is fixed.
    amount: Decimal
    operation_count: int


class BankReviewYear(BaseModel):
    year: int
    # Recurring payment questions are counted, not added: their answer moves no total.
    amount: Decimal
    count: int


class BankQuestionThreshold(BaseModel):
    """GET /banking/question-threshold — what moving the threshold would ask."""
    threshold: Decimal
    # Every debit nothing faces that the user has not typed, largest first: a
    # threshold asks those at or above it.
    amounts: list[Decimal]


class BankUnfacedContribution(BaseModel):
    """A deposit or a withdrawal declared on an investment account that no bank
    operation faces: the money came from, or went to, an account the app does
    not hold. Shown, never asked: no answer would change a total."""
    # The declared row, what POST /banking/hidden-contributions names.
    id: str
    day: date
    account_name: str
    amount: Decimal
    is_deposit: bool


class BankReviewQueue(BaseModel):
    """GET /banking/review-queue — every open question, heaviest first."""
    # What the flow and transfer questions can still move.
    total_amount: Decimal
    total_count: int
    # Recurring payments and income to confirm: asked in their own tab.
    recurring_count: int = 0
    # Over the whole history, whatever the year asked for.
    years: list[BankReviewYear]
    questions: list[BankReviewItem]
    # Narrowed to the year as the questions are, newest first.
    unfaced: list[BankUnfacedContribution] = []


class BankHistoryKind(str, Enum):
    """What the user did, as the history of their answers lists it."""
    TRANSFER = "transfer"
    NOT_TRANSFER = "not_transfer"
    REVERSAL = "reversal"
    CONTRIBUTION = "contribution"
    NOT_CONTRIBUTION = "not_contribution"
    # A type forced on one operation.
    TYPE = "type"
    RECURRING = "recurring"
    # A declared movement facing nothing, kept out of that list.
    HIDDEN = "hidden"


class BankHistoryOperation(BaseModel):
    id: str
    operation_date: date | None
    label: str | None
    amount: Decimal
    currency: str
    is_credit: bool
    account_name: str


class BankHistoryItem(BaseModel):
    """One decision of the user still in force: withdrawing it undoes it."""
    kind: BankHistoryKind
    id: str
    # None for a type forced before the date was kept.
    at: datetime | None
    type: CashflowType | None = None
    # The two legs of a pair, the operation of a type; a leg since deleted is
    # left out.
    operations: list[BankHistoryOperation] = []
    # A recurring payment's name; the investment account of a contribution decision.
    name: str | None = None
    # A recurring payment confirmed, or refused.
    confirmed: bool | None = None
    # A type chosen by hand that a pair recognised since outranks: said, never
    # replaced in silence.
    overridden_by_pair: bool = False
    # The declared movement a hidden one is, while it is still there.
    contribution: BankUnfacedContribution | None = None


class BankLedgerAccount(BaseModel):
    id: str
    name: str
    type: str
    institution: str | None
    currency: str
    balance: Decimal
    first_day: date | None
    # Its last sync when linked, its last operation otherwise.
    covered_until: date | None
    linked: bool


class BankLedgerGroup(BaseModel):
    """The operations of one counterpart in one direction (label_groups.py)."""
    key: str
    name: str
    is_credit: bool


class BankLedgerRow(BaseModel):
    id: str
    # Indexes into `accounts` and `groups`: repeated names would outweigh the rows.
    account: int
    group: int
    day: date | None
    # Unsigned, direction in `is_credit`, as the bank reports it.
    amount: Decimal
    currency: str
    is_credit: bool
    is_pending: bool
    label: str | None
    cashflow_type: CashflowType
    type_source: TypeSource
    type_rule_id: str | None = None
    transfer_status: BankTransferStatus | None
    # Whether the real cashflow counts it, and by how much in its type's own
    # direction: summing `signed` over the counted rows of a completed month
    # gives that month's real cashflow, type by type.
    counted: bool
    signed: Decimal
    # The question it carries, if any, and whether an answer still to come can
    # change how it counts.
    question: BankReviewKind | None
    open: bool
    # Index into `recurring`: set on counted rows whose spending is a counted
    # recurring payment's, or whose income a counted recurring income's, so
    # their `signed` add up to its figure.
    recurring: int | None = None
    # The bank's interest on a regulated savings account (R46).
    is_interest: bool = False


class BankLedgerRecurring(BaseModel):
    id: str | None
    key: str
    direction: RecurringDirection
    name: str
    cadence: RecurringCadence


class BankLedger(BaseModel):
    """GET /banking/ledger — every stored operation, typed, for the reader to
    filter and group on its own side."""
    currency: str
    accounts: list[BankLedgerAccount]
    groups: list[BankLedgerGroup]
    rows: list[BankLedgerRow]
    recurring: list[BankLedgerRecurring] = []


class TypeScope(str, Enum):
    """What a type correction reaches: every operation reading like this one
    on its account and direction, past and future, or this one alone."""
    LABEL = "label"
    OPERATION = "operation"


class BankTransactionTypeUpdate(BaseModel):
    """PUT /banking/transactions/{id}/type."""
    type: CashflowType
    scope: TypeScope = TypeScope.LABEL
    # With the operation scope, the other operations the user ticked in the
    # label's list, typed alike: same account and direction, no rule written.
    also: list[str] = Field(default_factory=list, max_length=1000)


class BankTransactionTypeResult(BaseModel):
    transaction: BankTransactionItem
    # Operations the label's rule now types across the whole history, pairs
    # left out; 1 for a correction of this operation alone.
    covered_count: int


class RuleMatch(str, Enum):
    """How a rule reaches labels: a rule given from an answer reaches its label
    and nearby ones; a rule written by hand, every label containing its text,
    or starting with it."""
    SIMILAR = "similar"
    CONTAINS = "contains"
    STARTS_WITH = "starts_with"


class BankTypeRuleItem(BaseModel):
    """GET /banking/type-rules."""
    id: str
    # None for a rule written over every account.
    account_id: str | None
    account_name: str | None
    is_credit: bool
    # The label's words, or the text of a rule written by hand, folded.
    signature: str
    match: RuleMatch = RuleMatch.SIMILAR
    # The most recent operation it types, to read the rule by; None when it
    # types nothing any more.
    label: str | None = None
    type: CashflowType
    operation_count: int
    created_at: datetime


class BankLabelSeparationItem(BaseModel):
    """GET /banking/label-separations: a label whose operations ask one by one."""
    id: str
    account_id: str
    account_name: str
    is_credit: bool
    # The label's words, or its whole text marked "#" when it has none.
    signature: str
    # Its most recent operation's, to read it by; None when none is left.
    label: str | None = None
    operation_count: int
    created_at: datetime


class BankLabelSeparationPreview(BaseModel):
    """GET /banking/transactions/{id}/separation: what separating its label
    withdraws, nothing written."""
    separated: bool
    # The label's operations on this account and direction.
    operation_count: int
    # The rule given from an answer on this label, deleted on separating.
    rule: BankTypeRuleItem | None = None
    # The label's operations a nearby label's rule types, which it no longer would.
    nearby_count: int = 0


class BankTypeRuleUpdate(BaseModel):
    """PATCH /banking/type-rules/{id}."""
    type: CashflowType


class BankTypeRuleWrite(BaseModel):
    """A rule written by hand: POST /banking/type-rules, PUT
    /banking/type-rules/{id} and their preview."""
    match: RuleMatch
    text: str = Field(max_length=200)
    # None: every account, those added later included.
    account_id: str | None = None
    is_credit: bool
    type: CashflowType
    # Saving only: hand the rule the operations typed by hand as something else.
    take_overrides: bool = False

    @field_validator("match")
    @classmethod
    def _written(cls, value: RuleMatch) -> RuleMatch:
        if value is RuleMatch.SIMILAR:
            raise ValueError("Une règle écrite contient un texte ou commence par lui.")
        return value


class BankRulePreviewOperation(BaseModel):
    id: str
    operation_date: date | None
    label: str | None
    amount: Decimal
    currency: str
    is_credit: bool
    account_name: str
    # How it counts now, before the rule.
    cashflow_type: CashflowType


class BankRulePreviewRule(BaseModel):
    """Another rule the new one takes operations from, or yields them to."""
    id: str
    match: RuleMatch
    signature: str
    # An operation it reads, to name a rule given from an answer by.
    label: str | None
    count: int


class BankRulePreviewKept(BaseModel):
    """Operations the rule reaches but does not type, and what keeps them."""
    reason: TypeSource
    count: int


class BankTypeRulePreview(BaseModel):
    """POST /banking/type-rules/preview: what a rule would do, nothing written."""
    # The text as it is matched: case, accents and runs of spaces folded.
    pattern: str
    touched_count: int
    # Those counted otherwise until now: what the rule actually changes.
    changed_count: int
    # Newest first, the first few only.
    touched: list[BankRulePreviewOperation]
    # Among the touched, those another rule counted until now.
    taken: list[BankRulePreviewRule]
    # Chosen by hand as another type: the choice holds, unless saved with
    # `take_overrides`. Newest first, the first few only.
    overridden_count: int
    overridden: list[BankRulePreviewOperation]
    # More precise rules that keep some of what it reaches.
    yielded: list[BankRulePreviewRule]
    # Everything it reaches and does not type, the overridden included.
    kept_count: int
    kept: list[BankRulePreviewKept]
    # Every operation on the rule's side (its account or all, its direction):
    # a rule reaching most of them is said to be one.
    side_count: int
    # The recurring payments or income it takes out of the fixed ones, by name.
    recurring: list[str] = []


class RecurringDecisionKind(str, Enum):
    CONFIRM = "confirm"
    REFUSE = "refuse"


class BankRecurringDecisionCreate(BaseModel):
    """POST /banking/recurring/decisions — answer for the series an
    operation belongs to."""
    transaction_id: str
    decision: RecurringDecisionKind
    name: str | None = None


class BankRecurringCreate(BaseModel):
    """POST /banking/recurring — mark an operation the detection missed."""
    transaction_id: str
    cadence: RecurringCadence | None = None
    name: str | None = None


class BankRecurringUpdate(BaseModel):
    """PATCH /banking/recurring/{id}. A field left out is unchanged; null
    clears it."""
    name: str | None = None
    cadence: RecurringCadence | None = None
    # What it is for; null files it back under « À classer ».
    nature: RecurringNature | None = None
    # The day the user ended it.
    ended_on: date | None = None


class RecurringOperationAction(str, Enum):
    INCLUDE = "include"
    EXCLUDE = "exclude"


class BankRecurringOperation(BaseModel):
    transaction_id: str
    action: RecurringOperationAction


class BankRecurringMerge(BaseModel):
    """The other recurring payment, by its decision or by any of its operations
    when it was never decided."""
    other_id: str | None = None
    other_transaction_id: str | None = None


class BankRecurringPriceChange(BaseModel):
    date: date
    before: Decimal
    after: Decimal
    percent: Decimal


class BankRecurringEpisode(BaseModel):
    start: date
    end: date


class BankRecurringMonth(BaseModel):
    # YYYY-MM
    month: str
    amount: Decimal
    # A merge's: what each of its parts paid that month, by part id.
    by_part: dict[str, Decimal] = {}


class BankRecurringPart(BaseModel):
    """One of the recurring payments a merge made one of: undone, it is listed
    on its own again. `id` is its decision's."""
    id: str
    name: str
    # The merged decision's own part: the one a merge is undone from, never undone itself.
    is_root: bool
    first_date: date
    last_date: date
    paid_total: Decimal
    transaction_ids: list[str]


class BankRecurringRename(BaseModel):
    date: date
    before: str
    after: str


class BankRecurringRefund(BaseModel):
    id: str
    date: date
    amount: Decimal
    label: str | None


class BankRecurringRefunds(BaseModel):
    total: Decimal
    items: list[BankRecurringRefund]


class BankRecurringRetyped(BaseModel):
    """A rule typing its latest payment otherwise: it is listed, never added up."""
    type: CashflowType
    rule_id: str


class BankRecurringItem(BaseModel):
    # The user's decision; None for a series never decided.
    id: str | None
    key: str
    direction: RecurringDirection
    # Its last operation, to act on it: answer, decide, list its operations.
    transaction_id: str
    name: str
    # What it is for, or where it comes from; None until the user files it.
    nature: RecurringNature | None = None
    state: RecurringState
    status: RecurringStatus
    # When `status` is stale: the day its account is known complete up to.
    covered_until: date | None = None
    cadence: RecurringCadence
    variable: bool
    amount: Decimal
    currency: str
    monthly_equivalent: Decimal
    annual_estimate: Decimal
    # What was actually paid, or received, over the last twelve months, extras
    # included, cancelled operations left out.
    paid_last_12_months: Decimal
    # The same over its whole history, then month by month, months without
    # any operation left out.
    paid_total: Decimal
    paid_by_month: list[BankRecurringMonth] = []
    first_date: date
    # Set when the first operation is within a due date of the account's first
    # operation: it may have started before the history does.
    since_at_least: bool = False
    last_date: date
    next_date: date
    occurrence_count: int
    extra_count: int
    accounts: list[str]
    price_changes: list[BankRecurringPriceChange] = []
    episodes: list[BankRecurringEpisode] = []
    renamed: list[BankRecurringRename] = []
    refunds: BankRecurringRefunds
    ended_on: date | None = None
    retyped: BankRecurringRetyped | None = None
    # Merged from several: each, the earliest first. Empty otherwise.
    parts: list[BankRecurringPart] = []


class BankRecurringResponse(BaseModel):
    """GET /banking/recurring — one direction at a time."""
    direction: RecurringDirection
    currency: str
    # The active ones counted, in `currency`: what is fixed.
    monthly_total: Decimal
    annual_total: Decimal
    items: list[BankRecurringItem]


# ---------------------------------------------------------------------------
# Real cashflow
# ---------------------------------------------------------------------------


class RealCashflowTotals(BaseModel):
    """What moved, by cashflow type, in the response's currency.

    `income` and `expenses` are net of their own reversals: a refund lowers the
    expenses. `saving` and `investment` are net too: money taken back from a
    savings account lowers `saving`. `neutral` is only informative, and never
    part of any other figure. `net` is what is left once spent, set aside and
    invested.
    """
    income: Decimal = Decimal("0")
    expenses: Decimal = Decimal("0")
    saving: Decimal = Decimal("0")
    investment: Decimal = Decimal("0")
    neutral: Decimal = Decimal("0")
    net: Decimal = Decimal("0")
    # What the income left once spent, before any of it was set aside. Taken
    # month by month, like `one_off`.
    cashflow: Decimal = Decimal("0")
    # The part of `expenses` spent on counted recurring payments, their refunds
    # taken off: already in `expenses`, never added to anything else.
    recurring: Decimal = Decimal("0")
    # The rest of `expenses`. Taken month by month, so a median month's is a
    # month's, never the difference of two medians.
    one_off: Decimal = Decimal("0")
    # The same split of `income`: what counted recurring income brought, and
    # the rest.
    recurring_income: Decimal = Decimal("0")
    one_off_income: Decimal = Decimal("0")
    # Percent of the income: what was not spent, and the part of it set aside
    # or invested. None without income to divide by.
    savings_rate: Decimal | None = None
    placed_rate: Decimal | None = None


class RealCashflowMonth(RealCashflowTotals):
    period: str  # YYYY-MM
    operation_count: int = 0
    # Suggested pairs and operations waiting on a flow question: what can
    # still move this month's figures.
    open_questions: int = 0
    # What those operations weigh.
    open_amount: Decimal = Decimal("0")
    # Spent far more than the year's other months.
    atypical: bool = False


class RealCashflowRecurring(BaseModel):
    """What one recurring payment, or income, weighed in a month."""
    id: str | None
    key: str
    name: str
    nature: RecurringNature | None = None
    amount: Decimal
    count: int


class RealCashflowUpcoming(BaseModel):
    """A due date of an active recurring payment, or income, still to come
    this month."""
    id: str | None
    key: str
    name: str
    date: date
    amount: Decimal


class RealCashflowExpense(BaseModel):
    id: str
    operation_date: date | None
    label: str | None
    amount: Decimal
    account_name: str


class RealCashflowCounterpart(BaseModel):
    """Where money went, or came from, read off the labels of one group."""
    group_key: str
    name: str
    amount: Decimal
    operation_count: int
    # Percent of what the listed direction weighs over the period.
    share: Decimal


class RealCashflowCoverageGap(BaseModel):
    """An account whose stored operations leave part of the period out: a
    transfer to it there cannot pair, and counts as spent."""
    account_id: str
    account_name: str
    first_day: date
    # The last day its operations are known complete: the last sync of a
    # linked account, the last operation of an imported one, or later the day
    # the user vouched nothing more happened.
    covered_until: date
    starts_late: bool
    ends_early: bool


class RealCashflowSafetyNet(BaseModel):
    """How many months of spending the money at hand would cover."""
    # Current and savings accounts, at their stored balance.
    available: Decimal
    savings: Decimal
    # Median over the last twelve completed months carrying operations.
    monthly_expenses: Decimal
    months: Decimal | None
    savings_months: Decimal | None
    # Balances not refreshed by a sync in the last week.
    stale_accounts: list[str]


class RealCashflowYear(BaseModel):
    """GET /banking/real-cashflow — one year of completed months."""
    year: int
    currency: str
    # From the year of the first stored operation to the current one.
    years_available: list[int]
    # Only completed months: the current one and later ones are left out.
    months: list[RealCashflowMonth]
    totals: RealCashflowTotals
    # Over the months carrying data, not the months elapsed.
    covered_months: int
    open_questions: int = 0
    open_amount: Decimal = Decimal("0")
    monthly_mean: RealCashflowTotals
    monthly_median: RealCashflowTotals
    # Shown, never removed from the totals.
    top_expenses: list[RealCashflowExpense]
    top_sources: list[RealCashflowCounterpart] = []
    top_destinations: list[RealCashflowCounterpart] = []
    other_currencies: list[BankFlowCurrencyTotal]
    # The previous year over the same months; None when it has none covered.
    previous_year_to_date: RealCashflowTotals | None = None
    # The current year only: its totals plus the median month for each month left.
    projection: RealCashflowTotals | None = None
    safety_net: RealCashflowSafetyNet | None = None
    coverage_gaps: list[RealCashflowCoverageGap] = []
    # The current year only: what the active recurring payments cost a month,
    # and what the active recurring income brings.
    running_recurring: Decimal | None = None
    running_recurring_income: Decimal | None = None


class RealCashflowYearTrend(BaseModel):
    """One calendar year of a window, reduced to its median month."""
    year: int
    covered_months: int
    monthly_median: RealCashflowTotals


class RealCashflowRecent(BaseModel):
    """The last completed months, however many are asked for: a window that
    does not reset every January."""
    first_period: str
    last_period: str
    currency: str
    # The first month holding a stored operation: how far back a trend can go.
    history_starts: str | None
    months: list[RealCashflowMonth]
    totals: RealCashflowTotals
    # Over the months carrying data, not the months asked for.
    covered_months: int
    open_questions: int = 0
    open_amount: Decimal = Decimal("0")
    monthly_mean: RealCashflowTotals
    monthly_median: RealCashflowTotals
    # Each calendar year the window touches, oldest first.
    years: list[RealCashflowYearTrend] = []
    top_expenses: list[RealCashflowExpense] = []
    top_sources: list[RealCashflowCounterpart] = []
    top_destinations: list[RealCashflowCounterpart] = []
    other_currencies: list[BankFlowCurrencyTotal] = []
    safety_net: RealCashflowSafetyNet | None = None
    coverage_gaps: list[RealCashflowCoverageGap] = []
    running_recurring: Decimal | None = None
    running_recurring_income: Decimal | None = None


class RealCashflowMonthDetail(BaseModel):
    """GET /banking/real-cashflow/months/{period} — one completed month."""
    period: str
    currency: str
    totals: RealCashflowTotals
    operation_count: int
    open_questions: int = 0
    open_amount: Decimal = Decimal("0")
    # The nearest completed months carrying data either side, if any.
    previous_period: str | None = None
    next_period: str | None = None
    other_currencies: list[BankFlowCurrencyTotal]
    top_expenses: list[RealCashflowExpense] = []
    top_sources: list[RealCashflowCounterpart] = []
    top_destinations: list[RealCashflowCounterpart] = []
    coverage_gaps: list[RealCashflowCoverageGap] = []
    recurring: list[RealCashflowRecurring] = []
    recurring_income: list[RealCashflowRecurring] = []


class RealCashflowPacePoint(BaseModel):
    day: int
    # None past today.
    spent: Decimal | None
    median: Decimal | None


class RealCashflowPace(BaseModel):
    """The month in progress against the median month, day by day."""
    # Pending card payments included: they are spent already.
    spent_to_date: Decimal
    # Over the last twelve completed months carrying operations; None without any.
    median_to_date: Decimal | None
    median_month: Decimal | None
    projection: Decimal | None
    curve: list[RealCashflowPacePoint]


class RealCashflowCurrent(RealCashflowPace):
    """GET /banking/real-cashflow/current — the month in progress against the
    months before it, day by day."""
    period: str
    currency: str
    day: int
    pending_to_date: Decimal
    open_amount: Decimal
    # The same reading with the counted recurring payments left out, this
    # month and the median ones alike (docs/bank-sorting.md, R57).
    without_recurring: RealCashflowPace | None = None
    upcoming: list[RealCashflowUpcoming] = []
    upcoming_amount: Decimal = Decimal("0")
    # The income still expected this month, apart: it moves no spending.
    upcoming_income: list[RealCashflowUpcoming] = []
    upcoming_income_amount: Decimal = Decimal("0")


class BankEntryCreate(BankEntryRequest):
    """An entry filed as it is typed (docs/bank-sorting.md, R56): what it is, or
    the movement on another account it pairs with — one or the other."""
    type: CashflowType | None = None
    transfer_with: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def _one_filing(self) -> "BankEntryCreate":
        if self.type is not None and self.transfer_with is not None:
            raise ValueError("Une opération est soit classée, soit appariée.")
        return self
