"""
CapitalView Database Models.

This module exports all SQLModel models for the application.
Import models from here to ensure all relationships are properly loaded.
"""
from .enums import (
    BankAccountType,
    CryptoTransactionType,
    PlacementType,
    PlacementEntryType,
    FlowType,
    Frequency,
    StockAccountType,
    StockTransactionType,
    AccountCategory,
)
from .user import User, UserSettings, UserAIProvider, TotpBackupCode
from .api_token import ApiToken
from .cashflow import Cashflow
from .bank import BankAccount
from .banking import (
    UserBankConnection,
    BankAuthorization,
    BankSession,
    BankAccountLink,
    BankTransaction,
    BankTransferDecision,
    BankContributionDecision,
    BankHiddenContribution,
    BankTransferPatterns,
    BankTypeRule,
    BankLabelSeparation,
    BankRecurringSeries,
)
from .stock import StockAccount, StockTransaction
from .crypto import CryptoAccount, CryptoTransaction
from .market import MarketAsset, MarketPriceHistory, MarketPrice
from .fund_exposure import FundExposure
from .card import Card
from .asset import Asset, AssetValuation
from .placement import PlacementAccount, PlacementEntry
from .community import CommunityProfile, CommunityPosition, CommunityFollow, CommunityPick
from .account_history import AccountHistory
from .analytics_cache import InvestorAnalyticsCache
from .notification import Notification, NotificationType
from .job_run import JobRun, JobStatus
from .rate_limit import RateLimitHit

__all__ = [
    # Enums
    "BankAccountType",
    "FlowType",
    "Frequency",
    "StockAccountType",
    "StockTransactionType",
    "CryptoTransactionType",
    "PlacementType",
    "PlacementEntryType",
    "AccountCategory",
    # Models
    "User",
    "UserSettings",
    "UserAIProvider",
    "TotpBackupCode",
    "ApiToken",
    "Cashflow",
    "BankAccount",
    "UserBankConnection",
    "BankAuthorization",
    "BankSession",
    "BankAccountLink",
    "BankTransaction",
    "BankTransferDecision",
    "BankContributionDecision",
    "BankHiddenContribution",
    "BankTransferPatterns",
    "BankTypeRule",
    "BankLabelSeparation",
    "BankRecurringSeries",
    "StockAccount",
    "StockTransaction",
    "CryptoAccount",
    "CryptoTransaction",
    "MarketAsset",
    "MarketPriceHistory",
    "FundExposure",
    "MarketPrice",
    "Card",
    "Asset",
    "AssetValuation",
    "PlacementAccount",
    "PlacementEntry",
    "CommunityProfile",
    "CommunityPosition",
    "CommunityFollow",
    "CommunityPick",
    "AccountHistory",
    "Notification",
    "JobRun",
    "InvestorAnalyticsCache",
    "JobStatus",
    "RateLimitHit",
    "NotificationType",
]
