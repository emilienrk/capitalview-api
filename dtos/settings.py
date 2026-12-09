"""User settings schemas."""

from pydantic import BaseModel, Field
from datetime import datetime


# ---------------------------------------------------------------------------
# AI Provider DTOs
# ---------------------------------------------------------------------------

class AIProviderConfig(BaseModel):
    """State of a single AI provider for a user (read-only)."""
    provider: str               # "google" | "anthropic" | "deepseek" | "openrouter"
    has_key: bool               # True if an API key is configured
    selected_model: str | None  # chat; None = automatic
    selected_vision_model: str | None = None  # photo import; None = automatic


class AIProviderUpdate(BaseModel):
    """Update the API key and/or models for a single provider; omitted fields are left unchanged."""
    api_key: str | None = None                 # None = delete the key
    selected_model: str | None = None          # chat; None = automatic
    selected_vision_model: str | None = None   # photo import; None = automatic


class AIProviderOption(BaseModel):
    """A selectable provider option returned by GET /settings/ai/options."""
    provider: str
    label: str
    has_key: bool


class AIModelOption(BaseModel):
    """A model the user's key can reach, as the provider lists it."""
    id: str
    label: str
    vision: bool  # reads images, so it can serve the photo import


class AIModelsResponse(BaseModel):
    """Response for GET /settings/ai/providers/{provider}/models."""
    models: list[AIModelOption]
    recommended: str | None  # what "automatic" (selected_model=None) calls for the chat
    # What it calls for the photo import (selected_vision_model=None); None when
    # the key reaches no model that reads images
    recommended_vision: str | None = None


class AIOptionsResponse(BaseModel):
    """Response for GET /settings/ai/options."""
    capabilities: dict[str, list[AIProviderOption]]  # {"vision": [...], "chat": [...]}


# ---------------------------------------------------------------------------
# User Settings DTOs
# ---------------------------------------------------------------------------

class UserSettingsUpdate(BaseModel):
    """Update user settings (all fields optional)."""
    objectives: str | None = None
    theme: str | None = None
    # Ids belong to the web client, which falls back to the default look on an
    # unknown one; the API only keeps them short and slug-shaped.
    ui_style: str | None = Field(None, max_length=32, pattern=r"^[a-z][a-z-]*$")
    ui_palette: str | None = Field(None, max_length=32, pattern=r"^[a-z][a-z-]*$")
    display_timezone: str | None = None  # IANA name; None = follow the browser
    display_locale: str | None = None  # BCP 47 tag; None = app default (fr-FR)
    flat_tax_rate: float | None = Field(None, ge=0, le=1)
    tax_pea_rate: float | None = Field(None, ge=0, le=1)
    yield_expectation: float | None = Field(None, ge=0, le=1)
    inflation_rate: float | None = Field(None, ge=0, le=1)
    crypto_module_enabled: bool | None = None
    crypto_mode: str | None = None
    crypto_auto_deposits: bool | None = None
    bank_module_enabled: bool | None = None
    bank_question_threshold: float | None = Field(None, ge=0, le=1_000_000)
    open_banking_enabled: bool | None = None
    cashflow_module_enabled: bool | None = None
    wealth_module_enabled: bool | None = None
    analysis_module_enabled: bool | None = None
    ai_feature_enabled: bool | None = None
    ai_vision_provider: str | None = None
    ai_chat_provider: str | None = None
    usd_eur_rate: float | None = Field(None, gt=0, le=10)
    benchmark_asset_key: str | None = None
    investment_plan: dict | None = None
    analysis_hidden_sections: list[str] | None = None


class UserSettingsResponse(BaseModel):
    """User settings response."""
    model_config = {"from_attributes": True}

    objectives: str | None = None
    theme: str = "system"
    ui_style: str = "current"
    ui_palette: str = "current"
    display_timezone: str | None = None
    display_locale: str | None = None
    flat_tax_rate: float = 0.30
    tax_pea_rate: float = 0.172
    yield_expectation: float = 0.05
    inflation_rate: float = 0.02
    crypto_module_enabled: bool = False
    crypto_mode: str = "SINGLE"
    crypto_auto_deposits: bool = False
    bank_module_enabled: bool = False
    bank_question_threshold: float = 500
    open_banking_enabled: bool = False
    cashflow_module_enabled: bool = True
    wealth_module_enabled: bool = False
    analysis_module_enabled: bool = False
    ai_feature_enabled: bool = False
    ai_vision_provider: str | None = None
    ai_chat_provider: str | None = None
    ai_providers: list[AIProviderConfig] = []  # configured providers with key state
    usd_eur_rate: float | None = None
    benchmark_asset_key: str | None = None
    investment_plan: dict | None = None
    analysis_hidden_sections: list[str] = []
    created_at: datetime
    updated_at: datetime
